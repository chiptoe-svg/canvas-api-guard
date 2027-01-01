#!/usr/bin/python3
# canvas_api_guard - an audited passthrough to the Canvas REST API.
#
# WHAT IT IS. A single-file, stdlib-only wrapper around the Canvas REST API. It gives the user
# (or an agent acting for them) exactly the access their Canvas token already grants - it adds
# NO capability - plus three things: a required confirmation before any write, with a record of
# WHICH KIND it was (a human at a TTY, or an explicit --yes); before/after evidence read back
# from Canvas; and an append-only JSON-lines log, a write recorded BEFORE it is sent and a
# read after it returns.
#
# THREAT MODEL - WHAT IT DOES NOT PROTECT AGAINST.
#   * It does not restrict what the token can reach. Scope is set in Canvas, not here.
#   * It does not stop anyone using curl, a browser or the Canvas UI instead. It is a chosen
#     path, not a chokepoint.
#   * It does not contain a determined user, or an agent that can run sudo: such an actor can
#     edit this script, delete the log, or bypass the tool entirely. install.sh prints optional
#     immutable/append-only commands that raise that cost without eliminating it, and the log
#     is not protected against root.
#   * It does not verify that the confirming human understood the change - only that a
#     confirmation of a recorded kind occurred.
#   * Under Codex: the sandbox is Codex's boundary and the rules file is Codex's prompt. Both
#     are configuration in the user's home directory, and the user can change them. A write
#     wrapped in a shell script, invoked by an unlisted path, or built through a variable may
#     miss the rules; it then runs inside the sandbox, fails there (no network, no credential
#     store), and Codex asks the person to escalate it - a prompt, not a silent write, as long
#     as approvals_reviewer is "user". A Codex write is logged as confirmation "yes-flag": the
#     person's approval happened in Codex's prompt, which this script cannot observe.
#   * The token is readable by any command running as the user OUTSIDE the sandbox, including
#     one the person approved without reading closely. Closing that requires running this
#     script as a different user; it is not done here. The shipped rules authorize only the
#     absolute, root-owned installed guard; the guard independently pins its host and log paths.
#   * Every read this script returns flows through the agent to its provider. Nothing here
#     changes where that data goes.
#
# WHAT IT DOES GIVE. A complete, append-only, local record of everything done through it, a
# read logged as one line and a write logged as three, and a required confirmation whose mode
# is recorded beside the change it authorised, or refused. Two invariants above all:
# THE TOKEN IS ONLY EVER SENT TO THE HOST RECORDED IN THE FIXED SYSTEM CONFIGURATION, and it is
# not read at all unless this file, its configuration and every directory above them are
# root-owned and not writable by group or others.
#
# READ TOP TO BOTTOM: constants, provenance, token, logging, host pinning,
# the one request function, gateway mode, attachment downloads, confirmation, evidence helpers,
# verbs, argparse.
#
# GATEWAY MODE. Off unless the fixed configuration names a loopback credential gateway, for a
# host service that runs this installed guard for agents. The guard then reads no token at all:
# the gateway adds it at the TLS boundary, the configuration fixes the gateway's address and the
# one CA bundle trusted, and nothing in the environment can name a host.
#
# EDGE SEAM. This file is also importable. An edge that runs the guard somewhere else, such as
# an agent's host service, replaces exactly seven module names and nothing else: read_token (the credential, or None when
# the edge's transport carries it), confirm (how a person approves a write), and check_provenance
# (what "installed correctly" means there) are looked up at call time; so are the three paths
# CONFIG_PATH, DEFAULT_LOG, and REVIEW_DIR, which are also read at call time. DEFAULT_DIR is
# inert: DEFAULT_LOG and REVIEW_DIR are derived from it once at import and nothing reads
# DEFAULT_DIR again, so replacing it after import does nothing. build_opener is different: it is
# called once at import to install urllib's opener, so an edge does not replace the name - it
# installs its own opener with urllib.request.install_opener. Every other property - host
# pinning, refusal before credential, the audit lines, evidence read-back - is shared and must
# not diverge. tools/replay-probe.py proves the host is unchanged.

import argparse, base64, datetime, getpass, hashlib, json, os, pwd, re, ssl, stat, subprocess, sys, tempfile, time
import urllib.parse, urllib.request

# --------------------------------------------------------------------------------- constants
USER_AGENT = "canvas-api-guard/1.29.0"
KEYCHAIN_SERVICE = "canvas-api-guard"
SECURITY_BIN = "/usr/bin/security"
SECRET_TOOL_PATHS = ("/usr/bin/secret-tool", "/usr/local/bin/secret-tool")
DEFAULT_DIR = os.path.join(pwd.getpwuid(os.getuid()).pw_dir, ".canvas-api-guard")
DEFAULT_LOG = os.path.join(DEFAULT_DIR, "audit.jsonl")
REVIEW_DIR = os.path.join(DEFAULT_DIR, "submission-reviews")
CONFIG_PATH = "/usr/local/etc/canvas-api-guard/config.json"  # root/admin-owned; not a secret
INSTALLED_CONFIG_PATH = CONFIG_PATH          # the offline-test seam: the suite patches
                                             # CONFIG_PATH to a throwaway file and the
                                             # provenance check below stands down. The
                                             # installed guard never does that.
WRITE_METHODS = ("POST", "PUT", "PATCH", "DELETE")
READ_VERBS = ("GET", "DOWNLOAD", "AUDIT")   # evidence verbs already logged as their own single line
TIMEOUT = 30
RETRY_WAITS = (2, 4, 8)            # seconds before each retry; Canvas sends no Retry-After
PAGE_CAP = 200                     # --all-pages: an upper bound, not a promise. A server that
                                   # keeps returning the same rel="next" would otherwise loop.
MAX_RESPONSE_BYTES = 8 * 1024 * 1024   # one response body. --all-pages is bounded separately by
                                       # PAGE_CAP; this bounds the single read underneath it.
REDACTED = "Bearer <redacted>"
GATEWAY_IDENTITY_ENV = "CANVAS_GUARD_IDENTITY"   # gateway mode only: the proxy credential
GATEWAY_GROUP_ENV = "CANVAS_GUARD_GROUP"         # gateway mode only: whose log and folder
AGENT_MARKERS = ("AI_AGENT", "CLAUDE_CODE_SESSION_ID", "CODEX_SANDBOX",
                 "CODEX_SANDBOX_NETWORK_DISABLED")   # names recorded if present; never values
_SOURCE = None
_RUN_ID = os.urandom(6).hex()

class GuardError(Exception):
    """Any refusal or failure the user should see as one clear line."""

class RequestFailure(GuardError):
    """A Canvas request failed; status is None for transport failures."""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status

class VerificationFailure(GuardError):
    """The write returned, but the required read-back did not prove the outcome."""

# -------------------------------------------------------------------------------- provenance
# Before the token is read, the guard proves it is the installed program: its own real path,
# the fixed configuration, and every directory above them must be owned by root and not
# writable by group or others. A source-tree copy can still show --version, a dry run and
# every refusal - none of those read a credential - but it cannot make a live request, which
# is exactly what the shipped Codex rules already assume. That proves provenance for a copy
# launched as a program; it says nothing about code exec'd in-process with forged globals, where
# the Codex rules' absolute-path match, not this check, is the load-bearing layer. The one
# exception here is the test seam: when CONFIG_PATH has been pointed at a throwaway config the
# check stands down, so the suite stays offline and root-free.
def trusted_path(path, label):
    """Refuse unless the resolved path and every ancestor are root-owned and not group- or
    world-writable. The message names the first component that failed."""
    real = os.path.realpath(path)
    components, current = [real], real
    while True:
        parent = os.path.dirname(current)
        if parent == current:
            break
        components.append(parent)
        current = parent
    for component in components:
        try:
            info = os.stat(component)
        except OSError as err:
            raise GuardError("cannot verify %s at %s: %s" % (label, component, err))
        if component == real and not stat.S_ISREG(info.st_mode):
            raise GuardError("%s must be a regular file: %s" % (label, real))
        if component != real and not stat.S_ISDIR(info.st_mode):
            raise GuardError("%s must live under directories only; %s is not one"
                             % (label, component))
        # Mode bits only; an ACL (macOS or POSIX) can grant write access this check cannot see.
        if info.st_uid != 0 or (info.st_mode & 0o022):
            raise GuardError("%s is not trustworthy: %s must be owned by root and not "
                             "writable by group or others" % (label, component))
    return real

def installed_guard_file():
    """The real path of the code that is running: __file__, never argv, which a wrapper controls."""
    running = globals().get("__file__")
    if not running:
        raise GuardError("the guard cannot prove its own path: __file__ is not set")
    return os.path.realpath(running)

def trusted_interpreter():
    """The interpreter executing this file must clear the same bar as the file itself. The
    shebang names an absolute path, but `python3 canvas_api_guard.py` still runs whatever
    python the caller's PATH supplies, and that process is the one that reads the keychain."""
    running = sys.executable
    if not running:
        raise GuardError("the guard cannot prove its interpreter: sys.executable is not set")
    return trusted_path(running, "the Python interpreter")

def check_provenance():
    """Prove the running guard is the installed, root-owned one, and that an equally trusted
    interpreter is executing it, before any credential use."""
    if CONFIG_PATH != INSTALLED_CONFIG_PATH:
        return                       # test seam: a throwaway config is never an installation
    trusted_path(installed_guard_file(), "the guard executable")
    trusted_interpreter()

# ------------------------------------------------------------------------------------- token
# read_token() is the only credential reader. Its value is used only to make an Authorization
# header for a pinned Canvas API request or a pinned Canvas attachment-download first hop; it is
# never printed, logged, echoed, stored in a file, or taken from argv or the environment. Under
# --dry-run, or on a refused write, it is never read. It lives in the macOS keychain or the Linux
# secret service; any other platform is refused. It returns the token, or None when an edge
# supplies the credential in transport; the host implementation never returns None.
def account_name():
    """The OS account running the guard, independent of forgeable USER/LOGNAME variables."""
    return pwd.getpwuid(os.getuid()).pw_name

def trusted_linux_secret_tool():
    """Return a fixed, root-owned secret-tool path; never select credential code from PATH."""
    for path in SECRET_TOOL_PATHS:
        try:
            info = os.stat(path)
        except OSError:
            continue
        if stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not (info.st_mode & 0o022):
            return path
    raise GuardError("trusted secret-tool not found at %s; install libsecret-tools "
                     "(Debian/Ubuntu) or libsecret (Fedora). There is no PATH, file, or "
                     "environment fallback." % " or ".join(SECRET_TOOL_PATHS))

def credential_command(action):
    """The platform command that reads ("read") or stores ("store") the token."""
    user = account_name()
    if sys.platform == "darwin":
        if not os.path.exists(SECURITY_BIN):
            raise GuardError("macOS keychain tool not found at %s; refusing to run" % SECURITY_BIN)
        if action == "read":
            return [SECURITY_BIN, "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", user, "-w"]
        return [SECURITY_BIN, "add-generic-password", "-U", "-s", KEYCHAIN_SERVICE, "-a", user, "-w"]
    if sys.platform.startswith("linux"):
        tool = trusted_linux_secret_tool()
        if action == "read":
            return [tool, "lookup", "service", KEYCHAIN_SERVICE, "account", user]
        return [tool, "store", "--label=" + KEYCHAIN_SERVICE, "service", KEYCHAIN_SERVICE,
                "account", user]
    raise GuardError("unsupported platform %r: the token can live only in the macOS keychain "
                     "or the Linux secret service" % sys.platform)

def read_token():
    proc = subprocess.run(credential_command("read"), stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE)
    if proc.returncode != 0:
        raise GuardError("no Canvas token stored for service '%s'. Run: "
                         "canvas_api_guard.py --set-token" % KEYCHAIN_SERVICE)
    token = proc.stdout.decode("utf-8").strip()
    if not token:
        raise GuardError("the credential store returned an empty token; run --set-token again")
    return token

def set_token():
    """Store a token through hidden terminal input, never argv, a file, or an env var.

    The token is read here with a hidden prompt, refused if empty, and handed to the credential
    store over stdin: twice on macOS, because security(1) asks for a new item's password and
    then a retype. Letting security prompt on the terminal itself was fragile: it discards any
    input that arrives before its prompt, so a quick paste plus Return stored an empty token."""
    command = credential_command("store")            # refuses an unsupported platform first
    if not sys.stdin.isatty():
        raise GuardError("token entry requires a visible terminal")
    secret = getpass.getpass("Canvas API token (hidden): ").strip()
    if not secret:
        raise GuardError("empty token; nothing stored")
    entries = 2 if sys.platform == "darwin" else 1
    proc = subprocess.run(command, input=((secret + "\n") * entries).encode("utf-8"),
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if proc.returncode != 0:
        raise GuardError("the credential store refused the token: %s"
                         % proc.stderr.decode("utf-8", "replace").strip())
    if read_token() != secret:
        raise GuardError("the token did not read back as stored; nothing usable was stored")
    print("stored for service=%s account=%s" % (KEYCHAIN_SERVICE, account_name()))

# ----------------------------------------------------------------------------------- logging
# One JSON object per line, file mode 0600. The "request" line is written and fsynced BEFORE
# the network call, the "response" line after it, and a "refusal" line stands alone. A request
# line with no matching response line means the call was attempted and did not complete.
# Response bodies and the token are never logged. Every line also carries a "source" object
# saying how the guard was invoked, for correlating a line with an agent's transcript or a
# person's terminal session.
def parent_process_name():
    """The parent process's command name, or None. Never raises: it is a hint, not a gate."""
    try:
        ppid = os.getppid()
        if sys.platform.startswith("linux"):
            with open("/proc/%d/comm" % ppid) as handle:
                return handle.read().strip() or None
        proc = subprocess.run(["ps", "-o", "comm=", "-p", str(ppid)], stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL)
        return os.path.basename(proc.stdout.decode("utf-8", "replace").strip()) or None
    except Exception:
        return None

def invocation_source():
    """How the guard was invoked, for correlating a log line with an agent's own transcript
    or a person's terminal session. It is NOT an identity: an environment can be forged and
    a parent can be a wrapper shell. The confirmation field says who confirmed a write."""
    global _SOURCE
    if _SOURCE is None:
        _SOURCE = {"tty": bool(sys.stdin.isatty()), "parent": parent_process_name(),
                   "agent_env": sorted(name for name in AGENT_MARKERS if name in os.environ)}
    return _SOURCE

def run_id():
    """One id for every record this process writes. A PID is reused; this is not, so a
    request, its evidence and its refusal cannot be read as belonging to a different run.
    Assigned at import, so no two threads can ever race to create it."""
    global _RUN_ID
    if _RUN_ID is None:          # only a test resets it
        _RUN_ID = os.urandom(6).hex()
    return _RUN_ID

def user_private(info, kind):
    """A real, non-symlink object of `kind` (stat.S_ISDIR or stat.S_ISREG), owned by the current
    user and closed to group and others: the one rule for everything this tool writes."""
    return (kind(info.st_mode) and not stat.S_ISLNK(info.st_mode)
            and info.st_uid == os.getuid() and not info.st_mode & 0o077)

def private_dir(directory):
    """Create (one level) or accept a real directory owned by the current user, mode 0700."""
    try:
        dinfo = os.lstat(directory)
    except FileNotFoundError:
        try:
            os.mkdir(directory, 0o700)
            dinfo = os.lstat(directory)
        except OSError as err:
            raise GuardError("cannot securely create audit directory %s: %s" % (directory, err))
    except OSError as err:
        raise GuardError("cannot inspect audit directory %s: %s" % (directory, err))
    if not user_private(dinfo, stat.S_ISDIR):
        raise GuardError("audit directory must be a real directory owned by the current "
                         "user and mode 0700: %s" % directory)

def secure_log_fd(log_path):
    """Open the fixed audit log without following a link; refuse weak ownership or modes."""
    directory = os.path.dirname(log_path)
    if directory:
        private_dir(directory)
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(log_path, flags, 0o600)
    except OSError as err:
        raise GuardError("cannot securely open audit log %s: %s" % (log_path, err))
    info = os.fstat(fd)
    if not user_private(info, stat.S_ISREG):
        os.close(fd)
        raise GuardError("audit log must be a regular file owned by the current user and mode 0600: %s"
                         % log_path)
    return fd

def write_all(fd, payload, label):
    """os.write is not guaranteed to write every byte in one call; an unchecked short write here
    silently truncates a record. Used by log_event and by audit prune's temp-file write, where a
    short write just before os.replace would swap in a truncated log. Fail loudly instead."""
    written = os.write(fd, payload)
    if written != len(payload):
        raise GuardError("%s: short write (%d of %d bytes); refusing to continue"
                         % (label, written, len(payload)))

def log_event(log_path, fields):
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    record = {"timestamp": stamp, "pid": os.getpid(), "run": run_id(),
              "source": invocation_source()}
    record.update(fields)
    line = (json.dumps(record, sort_keys=True, default=str) + "\n").encode("utf-8")
    fd = secure_log_fd(log_path)
    try:
        # One write on an O_APPEND descriptor, so a record longer than a pipe buffer cannot be
        # split across another writer's. This is not a lock: it removes interleaving, it does
        # not order two runs.
        write_all(fd, line, "audit log write")
        os.fsync(fd)
    finally:
        os.close(fd)
    return record

# ------------------------------------------------------------------------------- host pinning
# Every URL this tool builds comes from canvas_url(). A path carrying a scheme, a netloc or a
# ".." segment is refused: it could otherwise send the Authorization header off-host. And the
# host itself is pinned to the fixed, administrator-owned config file, so no command-line flag
# can point a request at another host.
def normalise_path(path):
    """Accept '/api/v1/x', 'api/v1/x' and 'x'; return '/api/v1/x' (plus any query string)."""
    raw = (path or "").strip()
    if not raw:
        raise GuardError("empty path")
    if any(ch.isspace() for ch in raw) or "\\" in raw:
        raise GuardError("path contains whitespace or a backslash: %r" % path)
    query = ""
    if "?" in raw:
        raw, query = raw.split("?", 1)
    if "%" in raw:
        raise GuardError("percent-encoding is not allowed in the path: %r; send the literal path, "
                         "and encode only query parameters" % path)
    split = urllib.parse.urlsplit(raw)
    if split.scheme or split.netloc or raw.startswith("//") or "://" in raw:
        raise GuardError("path must not contain a scheme or a host: %r" % path)
    clean = raw.strip("/")
    if ".." in clean.split("/"):
        raise GuardError("path must not contain '..': %r" % path)
    if clean != "api/v1" and not clean.startswith("api/v1/"):
        clean = "api/v1/" + clean
    return "/" + clean + (("?" + query) if query else "")

# Two path prefixes a faculty pilot never needs, refused for every verb including reads. This is
# deliberately not a list of "dangerous" operations: such a list invites the belief that what is
# missing from it is safe. Every other write is gated the way it always was, by a person seeing
# the URL and the changed fields and confirming.
OUT_OF_SCOPE = re.compile(r"^/api/v1/(accounts|developer_keys)(/|$)")

def refuse_out_of_scope(npath):
    if OUT_OF_SCOPE.match(npath):
        raise GuardError("this tool does not reach %s: account administration and developer "
                         "keys are outside its scope" % npath.split("?")[0])

GRAPHQL_PATH = "/api/graphql"
# The only GraphQL documents this program can send: two fixed mutations with typed variables,
# no text the caller composes. Canvas has no REST route for an assignment's post policy (source:
# config/routes.rb; lib/api/v1/assignment.rb#API_ALLOWED_ASSIGNMENT_INPUT_FIELDS), and the
# mutation writes the flag and nothing else (source: app/models/abstract_assignment.rb
# #ensure_post_policy): switching neither posts nor hides an existing grade.
POST_POLICY_MUTATION = ("mutation ($id: ID!, $manual: Boolean!) { "
                        "setAssignmentPostPolicy(input: {assignmentId: $id, postManually: $manual}) "
                        "{ postPolicy { postManually } } }")
# Hide already-posted grades for named students. Canvas runs it as a background job and changes
# only posted_at (source: app/graphql/mutations/hide_assignment_grades.rb; app/models/
# abstract_assignment.rb#hide_submissions), so the read-back polls posted_at until it clears.
HIDE_GRADES_MUTATION = ("mutation ($id: ID!, $students: [ID!]) { "
                        "hideAssignmentGrades(input: {assignmentId: $id, onlyStudentIds: $students}) "
                        "{ progress { state } } }")
HIDE_WAITS = (1, 2, 3, 4, 5)       # seconds between read-backs while the hide job runs
MAX_HIDE_STUDENTS = 50
MAX_DOWNLOAD_BYTES = 500 * 1024 * 1024   # one submitted attachment; a recorded speech fits
DOWNLOAD_DEADLINE = 15 * 60        # seconds for one attachment; TIMEOUT bounds each read only

def canvas_url(host, path, graphql=False):
    """The only place a URL is built. Pins the scheme and the host. graphql=True builds the one
    fixed non-REST path, for do_post_policy and do_hide_grades alone; every other caller goes through
    normalise_path, which prefixes /api/v1/ and therefore cannot reach it."""
    if not host:
        raise GuardError("no Canvas host configured in %s" % CONFIG_PATH)
    if "://" in host or "/" in host or "@" in host or any(c.isspace() for c in host):
        raise GuardError("invalid Canvas host: %r" % host)
    if graphql:
        npath = GRAPHQL_PATH
    else:
        npath = normalise_path(path)
        refuse_out_of_scope(npath)
    url = "https://" + host + npath
    check = urllib.parse.urlsplit(url)
    if check.scheme != "https" or check.netloc != host:
        raise GuardError("refusing a URL that leaves the pinned host: %r" % url)
    return url

# -------------------------------------------------------------------- the one request function
# There is exactly one call to urlopen in this file. Everything else routes through here, and
# the URL it opens is the one canvas_url() built: urllib would otherwise follow a redirect and
# forward the Authorization header to the new location, another host or an http:// downgrade
# included, so every redirect is refused instead.
class RefuseRedirects(urllib.request.HTTPRedirectHandler):
    """Installed as the opener below: no redirect is ever followed."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise GuardError("refusing to follow a redirect (%s) to %r: the token is sent only to "
                         "the pinned URL" % (code, newurl))

def build_opener():
    """The opener every pinned API call goes through: no environment proxy, and no redirect.

    An edge that fronts the guard with its own transport (a credential-injecting gateway with
    a pinned address and CA bundle) installs its own opener in place of this one."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), RefuseRedirects)

urllib.request.install_opener(build_opener())

# ------------------------------------------------------------------------------ gateway mode
# Turned on only by a "gateway" object in the fixed config, for a host service that runs this
# installed guard for agents (an agent never runs it itself). The guard then reads no token:
# its pinned requests go through a loopback credential-injecting gateway, which adds the
# person's token at the TLS boundary for the identity named in CANVAS_GUARD_IDENTITY. The
# config fixes where traffic goes (the loopback address and the one CA bundle trusted); the
# environment only chooses whose credential, and CANVAS_GUARD_GROUP which per-group log and
# review folder under the guard's own directory. Both are refused unless they are plain
# tokens, so neither can name a host. Outside gateway mode either one is refused, so a host
# service whose config lost its gateway object cannot fall back to a keychain token.
def gateway_settings(value):
    """Validate the config's gateway object: a loopback address and an absolute CA bundle."""
    if not isinstance(value, dict) or set(value) != {"address", "ca_bundle"}:
        raise GuardError("gateway must be {\"address\": \"127.0.0.1:PORT\", \"ca_bundle\": \"/path\"}")
    match = re.fullmatch(r"127\.0\.0\.1:([0-9]{1,5})", str(value["address"]))
    if not match or not 0 < int(match.group(1)) < 65536:
        raise GuardError("gateway address must be 127.0.0.1:PORT")
    bundle = value["ca_bundle"]
    if not isinstance(bundle, str) or not os.path.isabs(bundle) or not os.path.isfile(bundle):
        raise GuardError("gateway ca_bundle must be an absolute path to an existing file")
    if CONFIG_PATH == INSTALLED_CONFIG_PATH:
        trusted_path(bundle, "the gateway CA bundle")
    return {"address": value["address"], "ca_bundle": bundle}

def gateway_caller():
    """The identity and group from the environment, refused unless both are plain tokens."""
    identity = os.environ.get(GATEWAY_IDENTITY_ENV, "")
    group = os.environ.get(GATEWAY_GROUP_ENV, "")
    if not re.fullmatch(r"[A-Za-z0-9._~-]{1,64}:[A-Za-z0-9._~-]{1,512}", identity):
        raise GuardError("gateway mode needs %s set to the gateway's user:token" % GATEWAY_IDENTITY_ENV)
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", group):
        raise GuardError("gateway mode needs %s set to a group name (a-z, 0-9, -)" % GATEWAY_GROUP_ENV)
    return identity, group

class GatewayProxy(urllib.request.BaseHandler):
    """Tunnel every HTTPS request through the gateway. urllib's own ProxyHandler is not used:
    it consults no_proxy and the system's proxy exceptions, which could skip the gateway."""
    handler_order = 100                      # before HTTPSHandler opens the connection

    def __init__(self, address, identity):
        self.address = address
        self.authorization = "Basic " + base64.b64encode(identity.encode("ascii")).decode("ascii")

    def http_open(self, req):
        raise GuardError("refusing a plain-HTTP request in gateway mode: %s" % req.host)

    def https_open(self, req):
        req.add_header("Proxy-authorization", self.authorization)   # sent on CONNECT only
        req.set_proxy(self.address, "http")
        return None                          # HTTPSHandler now opens the tunnel

def gateway_opener(gateway, identity):
    """The pinned opener through the gateway: its CA bundle only, and no redirect."""
    context = ssl.create_default_context(cafile=gateway["ca_bundle"])
    return urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                       GatewayProxy(gateway["address"], identity),
                                       RefuseRedirects, urllib.request.HTTPSHandler(context=context))

class AttachmentRedirects(urllib.request.HTTPRedirectHandler):
    """Follow a Canvas attachment redirect over HTTPS only, carrying no credential.

    The first hop is already bearer-free, so no hop may reintroduce one: Authorization and
    Cookie are dropped, and Host and Proxy-Authorization are dropped so the client derives
    them for the new destination. Only the status, hostname and scope of a hop are recorded.
    """
    STRIPPED = ("authorization", "cookie", "host", "proxy-authorization")

    def __init__(self, host, trace):
        super().__init__()
        self.host, self.trace = host, trace

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = https_parts(newurl, "refusing a non-HTTPS or malformed attachment redirect")
        # Keep only status + hostname: never retain the access-bearing URL, its query, or body.
        self.trace.append({"status": int(code), "host": safe_url_host(newurl),
                           "scope": "pinned" if parsed.netloc == self.host else "external"})
        forwarded = dict((name, value) for name, value in req.headers.items()
                         if name.lower() not in self.STRIPPED)
        return urllib.request.Request(newurl, headers=forwarded, method="GET")

def open_request(request):
    """The one authenticated request. The installed opener refuses every redirect."""
    return urllib.request.urlopen(request, timeout=TIMEOUT)

def throttled(err):
    """Canvas's throttle refused the request, so nothing was applied. Canvas answers 403 by
    default, 429 where configured, with no quota left and, unlike every request it ran, no
    X-Request-Cost (source: app/middleware/request_throttle.rb#call). A request that ran can
    also leave the quota at or below zero, so the remaining header alone proves nothing."""
    headers = getattr(err, "headers", None) or {}
    if getattr(err, "code", None) not in (403, 429) or headers.get("X-Request-Cost") is not None:
        return False
    try:
        return float(headers.get("X-Rate-Limit-Remaining")) <= 0
    except (TypeError, ValueError):
        return False

def retryable(err, is_write, attempt):
    """A throttled request is retried, write or read. A 5xx is retried only for a read: a write
    Canvas answered with a 5xx may already be applied, so it is left to the read-back."""
    status = getattr(err, "code", None)
    server_error = isinstance(status, int) and 500 <= status <= 599
    return attempt < len(RETRY_WAITS) and (throttled(err) or (server_error and not is_write))

def open_attachment_request(request, host, trace):
    """Open a bearer-free Canvas file URL directly, never through a system proxy.

    canvas-cli's Go transport uses only explicit environment proxy settings. urllib on macOS can
    additionally inherit system proxy configuration, which would expose the temporary signed URL
    to that proxy and can change an external storage response. Attachment downloads therefore use
    no proxy at all; ordinary pinned API calls retain their existing network behavior.
    """
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                         AttachmentRedirects(host, trace))
    return opener.open(request, timeout=TIMEOUT)

# ------------------------------------------------------------------------ attachment downloads
# Everything below fetches a Canvas-issued file URL and records it without ever retaining the
# access-bearing URL, its query, or a response body.
def safe_download_failure(err):
    """Return non-secret evidence for an attachment-fetch failure.

    HTTPError.__str__, reason text, and headers can include a time-limited signed
    download URL.  Keep the useful HTTP status, but never serialize that detail.
    """
    status = getattr(err, "code", None)
    if not isinstance(status, int) or status < 100 or status > 599:
        status = None
    return {"error": type(err).__name__, "http_status": status,
            "response_host": safe_url_host(getattr(err, "url", ""))}

def https_parts(url, refusal):
    """Split a URL that must be absolute HTTPS with a host and no embedded credentials; every
    off-host hop this file will open is admitted through here, and nothing else is."""
    parsed = urllib.parse.urlsplit(url or "")
    if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password:
        raise GuardError(refusal)
    return parsed

def safe_url_host(url):
    """Return only a normalized hostname from a URL; never a path, query, port, or userinfo."""
    try:
        host = urllib.parse.urlsplit(url or "").hostname
    except ValueError:
        host = None
    return host.lower() if host and len(host) <= 253 else None

def safe_response_hop(response):
    """Capture safe final response evidence without preserving its URL or headers."""
    try:
        url = response.geturl()
    except (AttributeError, ValueError):
        url = ""
    status = getattr(response, "status", None)
    if not isinstance(status, int):
        try:
            status = response.getcode()
        except AttributeError:
            status = None
    return {"status": status if isinstance(status, int) else None, "host": safe_url_host(url)}

def redirect_stage(trace):
    return ",".join(hop["scope"] for hop in trace) or "none"

def send_request(cfg, method, path, body=None, graphql=False):
    """Perform an authenticated request to the pinned Canvas host, and log it.

    A write is logged before the call - so an interrupted write leaves a request line with no
    response beside it - and again afterwards. A read is logged once, after the fact: one line
    saying what was read, with what status, and how many bytes came back."""
    method = method.upper()
    url = canvas_url(cfg.host, path, graphql)
    npath = GRAPHQL_PATH if graphql else normalise_path(path)
    is_write = method in WRITE_METHODS
    if is_write:
        log_event(cfg.log_path, {
            "event": "request", "verb": method, "path": npath, "url": url, "kind": "write",
            "dry_run": cfg.dry_run, "confirmation": cfg.confirmation, "request_body": cap_logged(body)})
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
    payload = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        payload = json.dumps(body).encode("utf-8")
    if cfg.dry_run:                          # show the exact request and send nothing
        shown = dict(headers, Authorization=REDACTED)
        cfg.dry_run_request = {"dry_run": True, "method": method, "url": url,
                               "headers": shown, "body": body}
        if cfg.out == "json":                # stdout is machine-read: emit() prints the one
            return None                      # object, so nothing loose is printed here
        print("DRY RUN - nothing is sent and no token is read")
        print("  method   %s\n  url      %s" % (method, url))
        print("\n".join("  header   %s: %s" % (k, shown[k]) for k in sorted(shown)))
        print("  body     %s" % (json.dumps(body) if body is not None else "(none)"))
        return None
    if not is_write:
        os.close(secure_log_fd(cfg.log_path))  # a read logs nothing yet, but must still be
                                                # gated on a secure log before the network call
    check_provenance()                       # before the keychain, before the network
    gateway = getattr(cfg, "gateway", None)  # an edge may build its own cfg without it
    token = None if gateway else read_token()   # the only credential read; None = the
    if token is not None:                    # gateway or an edge's transport carries it instead
        headers["Authorization"] = "Bearer " + token                       # the only use
    request = urllib.request.Request(url, data=payload, headers=headers, method=method)
    event = "response" if is_write else "read"
    attempt = 0
    while True:
        try:
            raw = open_request(request)
            status, head, text = raw.status, dict(raw.headers), raw.read(MAX_RESPONSE_BYTES + 1)
            raw.close()
            break
        except Exception as err:                   # HTTPError, DNS, TLS, timeout, ...
            status = getattr(err, "code", None)
            retry = retryable(err, is_write, attempt)
            log_event(cfg.log_path, dict({"event": event, "verb": method, "path": npath,
                                          "ok": False, "status": status,
                                          "error": type(err).__name__},
                                         **({"will_retry": True} if retry else {})))
            if retry:
                try:
                    err.close()
                except Exception:
                    pass
                time.sleep(RETRY_WAITS[attempt])
                attempt += 1
                continue
            if is_write and isinstance(status, int) and 400 <= status < 500 and status != 401:
                # Canvas refused the write and usually says why in the body ("Can't unpublish if
                # there are student submissions"). A write 4xx is re-raised as a refusal and never
                # recorded as evidence, so the body reaches the person on stderr and not the log;
                # a read 4xx can become an uncertain note in the log, so reads keep the bare line.
                raise RequestFailure("%s %s failed: %s: %s%s"
                                     % (method, url, type(err).__name__, err, canvas_explanation(err)),
                                     status=status)
            if status == 401 and gateway:
                raise RequestFailure("%s %s failed: Canvas refused the token the credential "
                                     "gateway added (401): it has expired or been revoked. Store a "
                                     "new token for this person in the gateway; this install keeps "
                                     "no token of its own" % (method, url), status=status)
            if status == 401:
                # The token, not the request: expired, revoked, or deleted from Approved
                # Integrations. Name the one fix, or the agent rewrites the request instead.
                raise RequestFailure("%s %s failed: Canvas refused the stored token (401): it has "
                                     "expired or been revoked. Make a new token at https://%s/profile/"
                                     "settings, then run in Terminal: /usr/local/libexec/"
                                     "canvas_api_guard.py --set-token" % (method, url, cfg.host),
                                     status=status)
            if gateway and status is None and not isinstance(err, GuardError):
                # A gateway's own error text may echo the identity; a certificate verdict cannot.
                verdict = getattr(getattr(err, "reason", err), "verify_message", None)
                raise RequestFailure("%s %s failed: %s%s (the credential gateway's message is not "
                                     "shown)" % (method, url, type(err).__name__,
                                                 ": certificate: %s" % verdict if verdict else ""),
                                     status=status)
            raise RequestFailure("%s %s failed: %s: %s"
                                 % (method, url, type(err).__name__, err), status=status)
    if len(text) > MAX_RESPONSE_BYTES:
        log_event(cfg.log_path, {"event": event, "verb": method, "path": npath, "ok": False,
                                 "status": status, "error": "ResponseTooLarge"})
        # RequestFailure, not GuardError: on a write this reaches send_write, which treats a
        # non-4xx as uncertain. The write was sent; only its result is unreadable.
        raise RequestFailure("%s %s returned more than the %d-byte limit; narrow the request "
                             "with --fields, a smaller per_page, or a more specific path"
                             % (method, npath, MAX_RESPONSE_BYTES), status=status)
    log_event(cfg.log_path, {"event": event, "verb": method, "path": npath, "status": status,
                             "ok": True, "bytes": len(text)})
    try:
        data = json.loads(text.decode("utf-8")) if text else None
    except ValueError:
        data = None
    return {"status": status, "headers": head, "data": data}

# ------------------------------------------------------------------------------ confirmation
# Reads need no confirmation. Writes need one, and the KIND of it is recorded in the log.
# A write that cannot be confirmed is refused by refuse_unconfirmed_write() before anything
# else happens; with a TTY the pre-read runs first so the prompt can show the change.
EXPLANATION_CHARS = 300

def error_messages(value):
    """Every "message" inside Canvas's error JSON, with its field name when keyed by field:
    [{"message": m}], {"field": [{"message": m}]}, or a bare {"message": m}."""
    if isinstance(value, dict):
        if "message" in value:
            return [str(value["message"])]
        found = []
        for key, inner in value.items():
            found.extend("%s: %s" % (key, m) for m in error_messages(inner))
        return found
    if isinstance(value, list):
        found = []
        for inner in value:
            found.extend(error_messages(inner))
        return found
    return [str(value)] if value not in (None, "") else []

def canvas_explanation(err):
    """Canvas's stated reason for a refused write, from the error body: the messages of a JSON
    errors object, else the body's text, cut at EXPLANATION_CHARS. Empty when there is none."""
    try:
        raw = err.read(MAX_RESPONSE_BYTES) if hasattr(err, "read") else b""
    except Exception:
        return ""
    text = " ".join(raw.decode("utf-8", "replace").split())
    if not text:
        return ""
    try:
        data = json.loads(text)
        messages = error_messages(data.get("errors", data.get("message"))) if isinstance(data, dict) else []
        text = "; ".join(messages) or text
    except ValueError:
        pass
    if len(text) > EXPLANATION_CHARS:
        text = text[:EXPLANATION_CHARS] + "..."
    return " - Canvas says: " + text

def refuse_unconfirmed_write(cfg, verb, path):
    """Refuse an unconfirmable write BEFORE the keychain is touched, before the pre-read and
    before any network call - so the refusal can be demonstrated with no token at all."""
    if verb.upper() not in WRITE_METHODS or cfg.dry_run or cfg.yes or sys.stdin.isatty():
        return
    log_event(cfg.log_path, {"event": "refusal", "verb": verb.upper(), "kind": "write",
                             "path": normalise_path(path), "confirmation": "refused-no-tty"})
    raise GuardError("refusing to write without confirmation: stdin is not a terminal; pass "
                     "--yes to confirm non-interactively, which will be recorded in the log")

PUBLISHABLE = re.compile(r"^/api/v1/courses/\d+/(quizzes|assignments)(/\d+)?(\?.*)?$")

# A draft path is exact, segment by segment: the kind, optionally one item, optionally one of
# the nested collections a build needs (a submission is never one), optionally its id. Nothing
# open-ended, no empty segment, no query string (Canvas reads parameters there too).
DRAFTABLE = re.compile(r"^/api/v1/courses/([0-9]+)/(quizzes|assignments|pages|discussion_topics)"
                       r"(?:/([^/?]+)(?:/(questions|groups|reorder|overrides)(?:/[0-9]+)?)?)?$")
WRAPPER = {"quizzes": "quiz", "assignments": "assignment", "pages": "wiki_page",
           "discussion_topics": None}       # where Canvas reads each kind's parameters
SAFE_SWITCH = {"published": False, "is_announcement": False, "hide_from_students": True}

def live_switches(obj):
    """Every (key, value) at any depth of a body, lists included, whose key can make something
    visible to students. flatten_leaves stops at lists; this must not."""
    found = []
    if isinstance(obj, dict):
        for key, value in obj.items():
            if key in SAFE_SWITCH:
                found.append((key, value))
            found.extend(live_switches(value))
    elif isinstance(obj, list):
        for item in obj:
            found.extend(live_switches(item))
    return found

def prove_draft(cfg, method, path, body):
    """The draft verb writes without a person's approval, so it may only touch what no student
    can see: a new or existing UNPUBLISHED quiz, assignment, page or discussion, or the
    questions, groups or overrides under one. Three proofs, all before the write: the path is
    exactly one of those; the body never turns "published" or "is_announcement" on anywhere
    (nor "hide_from_students" off), and a create says "published": false where Canvas reads it
    for that kind, because Canvas publishes pages and discussions by default; and an existing
    object, or the parent of a nested path, reads back published == false right now. Anything
    else is a normal write - the person's approval is the one gate, at publish time."""
    npath = normalise_path(path)
    match = DRAFTABLE.match(npath)
    switches = live_switches(body)
    unsafe = sorted(set(key for key, value in switches if value is not SAFE_SWITCH[key]))
    reason = None
    if not match:
        reason = ("draft only writes courses/N/quizzes, assignments, pages or discussion_topics, "
                  "an item of one, or its questions, groups or overrides, with no query string; "
                  "anything else is a normal write with approval")
    elif method.lower() == "delete" and not match.group(4):
        reason = ("draft never deletes courses/%s/%s: unpublished work is still faculty work "
                  "and deleting it is not reversible. Use delete with --dry-run, then --yes. "
                  "Draft may still delete the questions, groups or overrides under an "
                  "unpublished item." % (match.group(1), match.group(2)))
    elif unsafe:
        reason = ("draft never turns %s on; publishing is a normal write with approval"
                  % " or ".join(unsafe))
    elif not match.group(3):
        course, kind = match.group(1), match.group(2)
        params = body if not WRAPPER[kind] else (
            body.get(WRAPPER[kind]) if isinstance(body, dict) else None)
        if not isinstance(params, dict) or params.get("published") is not False:
            reason = ('a draft create must say "published": false %s'
                      % ('inside "%s"' % WRAPPER[kind] if WRAPPER[kind] else "at the top level"))
    elif not cfg.dry_run:                        # a dry run sends nothing, reads included
        course, kind, item = match.group(1, 2, 3)
        try:
            parent = send_request(cfg, "GET", "/api/v1/courses/%s/%s/%s" % (course, kind, item))
        except RequestFailure as err:
            parent = None
            reason = "%s/%s could not be read (%s), so it is not proved unpublished" % (kind, item, err)
        parent_obj = parent["data"] if parent and isinstance(parent.get("data"), dict) else {}
        if reason is None and parent_obj.get("published") is not False:
            reason = ("%s/%s is published (published %r): a change students can see needs "
                      "approval - use %s with --dry-run, then --yes"
                      % (kind, item, parent_obj.get("published"), method))
    if reason is None:
        return
    log_event(cfg.log_path, {"event": "refusal", "verb": method.upper(), "kind": "write",
                             "path": npath, "confirmation": "refused-not-draft"})
    raise GuardError(reason)

def do_draft(cfg, method, path, body):
    """draft <method> <path>: the write itself is the ordinary post/put/patch/delete, with the
    confirmation recorded as "draft" instead of asked for, once prove_draft has shown that
    nothing a student can see changes."""
    prove_draft(cfg, method, path, body)
    cfg.draft = True
    VERBS[method](cfg, path, body)

def refuse_premature_publish(cfg, verb, path, body, before=None):
    """A quiz or assignment must not go live in the call that creates it, and a quiz with no
    questions must not be published at all: students would see and take a 0-point quiz. Create
    unpublished, finish it, read it back, then publish with a separate update."""
    if not isinstance(body, dict):
        return
    leaves = flatten_leaves(body)
    if not any(name.split(".")[-1] == "published" and value is True for name, value in leaves.items()):
        return
    npath = normalise_path(path)
    match = PUBLISHABLE.match(npath)
    if not match:
        return
    kind, item = match.group(1), match.group(2)
    reason = None
    if verb.upper() == "POST" and not item:
        reason = ("refusing to create a %s already published: create it unpublished, finish it, "
                  "read it back, then publish with a separate put" % kind[:-1])
    elif kind == "quizzes" and item and isinstance(before, dict) and not before.get("question_count"):
        reason = ("refusing to publish a quiz with no questions (question_count %r): add the "
                  "questions and read them back first" % before.get("question_count"))
    if reason is None:
        return
    log_event(cfg.log_path, {"event": "refusal", "verb": verb.upper(), "kind": "write",
                             "path": npath, "confirmation": "refused-premature-publish"})
    raise GuardError(reason)

def confirm(cfg, lines):
    """Show the change and record how it was confirmed. Under -o json stdout is machine-read -
    Specialized Functions parse it - so the preamble goes to stderr, where a person still sees
    it and stdout carries only the evidence object."""
    if cfg.dry_run:
        return "dry-run"
    shown = sys.stderr if cfg.out == "json" else sys.stdout
    for line in lines:
        print(line, file=shown)
    if cfg.draft:
        print("confirmation: draft - unpublished content, no student can see it", file=shown)
        return "draft"
    if cfg.yes:
        print("confirmation: --yes was passed explicitly", file=shown)
        return "yes-flag"
    if not sys.stdin.isatty():          # unreachable from the CLI: main() refuses earlier
        raise GuardError("refusing to write without confirmation: stdin is not a terminal")
    print("Type 'yes' to proceed: ", end="", flush=True, file=shown)
    if input().strip().lower() != "yes":
        raise GuardError("not confirmed; nothing was sent")
    return "human-tty"

# -------------------------------------------------------------------------- evidence helpers
def flatten_leaves(obj, prefix=""):
    """{'submission': {'posted_grade': 95}} -> {'submission.posted_grade': 95}"""
    if not isinstance(obj, dict):
        return {prefix.rstrip("."): obj}
    out = {}
    for key in obj:
        out.update(flatten_leaves(obj[key], prefix + key + "."))
    return out

SCORE_TOLERANCE = 0.005        # Canvas rounds a score to two decimals

def number_or_none(value):
    """The numeric value of a Canvas number or numeric string, or None."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return None

def instant_or_none(value):
    """The instant a timezone-aware ISO 8601 string names, or None. Canvas stores and returns
    UTC ("2026-09-28T03:59:00Z") while a request may carry an offset
    ("2026-09-27T23:59:00-04:00"); the same moment written two ways is not the same string,
    and comparing strings declared every correct date write uncertain (seen live 2026-09-22).
    A value without a zone names no instant - Canvas decides its zone - so it stays a string."""
    if not isinstance(value, str) or "T" not in value:
        return None
    try:
        parsed = datetime.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None

def read_field_for(leaf, requested):
    """The response field name(s), in priority order, that can prove this requested write
    parameter. Canvas does not return the parameter it accepted: submission[excuse] comes back
    as "excused", and a grade comes back in several fields at once. A numeric posted_grade is
    proved by the score Canvas entered, a letter or complete/incomplete grade by the grade
    string. (The same choice canvas-cli makes in commands/submissions_readback.go.)"""
    if leaf == "excuse":
        return ("excused",)
    if leaf == "posted_grade":
        return (("entered_score", "score") if number_or_none(requested) is not None
                else ("entered_grade", "grade"))
    return (leaf,)

def combined_match(results):
    """One verdict for a structured value: any disproved member disproves it; otherwise it is
    proved when at least one member was proved, and unknown when none was."""
    if any(result is False for result in results):
        return False
    return True if any(result is True for result in results) else None

# Canvas adds its account's mobile overrides to every rich-text field it returns over the API:
# lib/api.rb#api_user_content -> Html::Content.rewrite_outgoing ->
# lib/api/html/content.rb#add_overrides_to_html prepends one <link rel="stylesheet" href=URL>
# per mobile_css_overrides URL and appends one <script src=URL></script> per mobile_js_overrides
# URL, built with Nokogiri create_element(rel, href / src) and so serialised in exactly these
# shapes. They are never stored, so they are set aside from the READ-BACK, in rich-text fields
# only, and only these shapes at the edges. Canvas's sanitizer (gems/canvas_sanitize/lib/
# canvas_sanitize/canvas_sanitize.rb) allows neither <link> nor <script> in rich text, so such a
# tag there can only be the injected one. Names of the read fields (lib/api/v1/quiz_question.rb,
# the assignment, page and discussion JSON); answer_html and comments_html are not read fields.
RICH_TEXT_FIELDS = ("description", "message", "body", "question_text", "syllabus_body", "html",
                    "correct_comments_html", "incorrect_comments_html", "neutral_comments_html")
OVERRIDE_LINKS = re.compile(r'^(?:<link rel="stylesheet" href="[^"<>]*">)+')
OVERRIDE_SCRIPTS = re.compile(r'(?:<script src="[^"<>]*"></script>)+$')

def matches(requested, got, field=None):
    """Whether a read-back value proves the requested one: numbers within Canvas's rounding,
    letters case-insensitively, with posted_grade pass/fail read back as complete/incomplete.
    Canvas's resource[][field] write shapes (a quiz question's answers, a quiz_submissions
    envelope) send a list or an object where the read-back holds the same shape, so those are
    compared member by member: a key the read-back does not expose is unknown and disproves
    nothing, exactly as an unexposed top-level field is."""
    if isinstance(requested, dict):
        if not isinstance(got, dict):
            return None
        return combined_match([matches(requested[key], got[key], key)
                               for key in requested if key in got])
    if isinstance(requested, list):
        if not isinstance(got, list) or len(got) < len(requested):
            return None
        return combined_match([matches(requested[i], got[i]) for i in range(len(requested))])
    if field in RICH_TEXT_FIELDS and isinstance(requested, str) and isinstance(got, str) \
            and requested != got:
        got = OVERRIDE_SCRIPTS.sub("", OVERRIDE_LINKS.sub("", got))
    if isinstance(requested, str) and not requested.strip():     # a cleared grade reads back null
        return got is None or (isinstance(got, str) and not got.strip())
    want, have = number_or_none(requested), number_or_none(got)
    if want is not None and have is not None:
        return abs(have - want) <= SCORE_TOLERANCE
    when, stored = instant_or_none(requested), instant_or_none(got)
    if when is not None and stored is not None:
        return when == stored
    aliases = {"pass": "complete", "fail": "incomplete"}
    norm = lambda v: aliases.get(str(v).strip().lower(), str(v).strip().lower())
    return norm(got) == norm(requested)

# Body keys that are response fields rather than resource wrappers. flatten_leaves() would
# reduce {"rubric_assessment": {"_1234": {"points": 8}}} to the leaf "points", which is not a
# field of the submission object. Canvas returns the assessment under the same key, one level
# deeper, keyed by criterion id (with include[]=rubric_assessment), so each criterion is
# compared there as a structured value - matches() already does dicts member by member.
RESPONSE_FIELDS = ("rubric_assessment",)

def compare_fields(body, before, after):
    """Canvas wraps a write body in a resource key ({"submission": {...}}) while the read-back
    object does not, so each requested leaf is compared BY NAME with the field that proves it.
    Before and after are read from that one field, chosen from the after object, so a single
    name labels both. A leaf the object does not expose at all cannot prove or disprove
    anything: its match is null, and the caller treats that as unverified, never as failed.
    A key in RESPONSE_FIELDS is not a wrapper: one row per sub-key, resolved at "key.sub".
    A sub-key missing from an exposed parent is disproved; a parent the read-back does not
    expose at all proves nothing. An object Canvas wraps in one key (a late policy is
    {"late_policy": {...}}) is compared inside that key when the body names only that key."""
    rows, plain = [], {}
    shape = after if after is not None else before     # the confirmation has no read-back yet
    if isinstance(shape, dict) and len(shape) == 1 and len(body or {}) == 1:
        key = next(iter(shape))     # Canvas's wrapped object: GET courses/:id/late_policy
        if key in body and key not in RESPONSE_FIELDS and isinstance(shape[key], dict) \
                and isinstance(body[key], dict):
            # returns {"late_policy": {...}} (LatePolicySerializer: root :late_policy)
            before = before.get(key) if isinstance(before, dict) else before
            after = after[key] if after is not None else None
            body = body[key]
    after_obj = after if isinstance(after, dict) else {}
    before_obj = before if isinstance(before, dict) else {}
    for key in (body or {}):
        if key in RESPONSE_FIELDS and isinstance(body[key], dict):
            parent_exposed = isinstance(after_obj.get(key), dict)
            got = after_obj.get(key) if parent_exposed else {}
            was = before_obj.get(key) if isinstance(before_obj.get(key), dict) else {}
            for sub in sorted(body[key]):
                name = "%s.%s" % (key, sub)
                if sub in got:
                    match = matches(body[key][sub], got[sub])
                else:
                    match = False if parent_exposed else None
                rows.append({"field": name, "read_field": name, "requested": body[key][sub],
                             "before": was.get(sub), "after": got.get(sub), "match": match})
        else:
            plain[key] = body[key]
    flat = flatten_leaves(plain)
    for dotted in sorted(flat):
        leaf, requested = dotted.split(".")[-1], flat[dotted]
        if dotted == "comment.text_comment":
            rows.append(comment_row(requested, before, after))
            continue
        names = read_field_for(leaf, requested)
        name = next((n for n in names if n in after_obj), names[-1])
        exposed = isinstance(after, dict) and name in after_obj
        rows.append({"field": leaf, "read_field": name, "requested": requested,
                     "before": before.get(name) if isinstance(before, dict) else None,
                     "after": after_obj.get(name),
                     "match": matches(requested, after_obj.get(name), name) if exposed else None})
    return rows

# A submission comment is stored stripped (Submission#add_comment) and then HTML-sanitized
# (SubmissionComment: sanitize_field :comment), so "Q1 & Q2" is stored as "Q1 &amp; Q2" and a
# CRLF as LF. include[]=submission_comments returns Nokogiri::HTML(stored).text, which decodes
# that back (lib/api/v1/submission.rb, lib/api/v1/submission_comment.rb); text holding real
# tags reads back without them and so stays unproved. Ruby's String#strip removes these.
SUBMISSION = re.compile(r"^/api/v1/(?:courses|sections)/[^/]+/assignments/[^/]+/"
                        r"(?:anonymous_)?submissions/[^/]+$")
RUBY_WHITESPACE = " \t\n\v\f\r\x00"

def comment_row(requested, before, after):
    """A comment is proved by one more stored comment with exactly its text than the
    submission held before the write, so an identical earlier comment proves nothing. The
    before and after columns are those counts. Unknown unless both reads exposed comments."""
    text = requested.strip(RUBY_WHITESPACE).replace("\r\n", "\n").replace("\r", "\n") \
        if isinstance(requested, str) else requested
    def count(obj):
        comments = obj.get("submission_comments") if isinstance(obj, dict) else None
        if not isinstance(comments, list):
            return None
        return sum(1 for c in comments if isinstance(c, dict) and c.get("comment") == text)
    was, now = count(before), count(after)
    return {"field": "text_comment", "read_field": "submission_comments",
            "requested": requested, "before": was, "after": now,
            "match": now > was if was is not None and now is not None else None}

def update_read_path(path, body):
    """Where do_update reads before and after: the write path, with
    include[]=submission_comments added when the write comments on a submission. An
    empty comment is refused: Canvas strips it, answers 200 and creates nothing."""
    comment = body.get("comment")
    if not isinstance(comment, dict) or "text_comment" not in comment \
            or not SUBMISSION.match(normalise_path(path).split("?")[0]):
        return path
    text = comment["text_comment"]
    if not isinstance(text, str) or not text.strip(RUBY_WHITESPACE):
        raise GuardError("refusing an empty comment[text_comment]: Canvas answers 200 and "
                         "creates no comment; leave text_comment out instead")
    return path + ("&" if "?" in path else "?") + "include[]=submission_comments"

def summarise(obj, limit=10):
    return dict((k, obj[k]) for k in sorted(obj)[:limit]) if isinstance(obj, dict) else None

def target_identity(*objects):
    """Return the student/user identity Canvas supplied, for human and audit evidence.

    Canvas submission responses normally expose user_id and may include a user object when
    include[]=user is requested. A name is never guessed from another field.
    """
    identity = {}
    for obj in objects:
        if not isinstance(obj, dict):
            continue
        user = obj.get("user") if isinstance(obj.get("user"), dict) else {}
        if identity.get("user_id") is None:
            identity["user_id"] = user.get("id", obj.get("user_id"))
        if not identity.get("student_name"):
            identity["student_name"] = (user.get("name") or user.get("display_name")
                                        or user.get("sortable_name"))
    return dict((key, value) for key, value in identity.items() if value is not None)

def write_evidence(cfg, verb, path, resp, **extra):
    """What every write records before verification: what was sent, where, on whose
    confirmation, with what status."""
    return dict({"verb": verb, "path": normalise_path(path), "url": canvas_url(cfg.host, path),
                 "confirmation": cfg.confirmation,
                 "status": resp["status"] if resp else None}, **extra)

UNVERIFIABLE = ("nothing about the write could be verified: the read-back object exposed none "
                "of the requested fields")

def uncertain(cfg, evidence, reason):
    """Record the failed verification and return a non-success outcome to the caller."""
    evidence["verification"] = "failed"
    evidence["note"] = "WRITE STATUS UNCERTAIN: " + reason
    emit(cfg, evidence)
    raise VerificationFailure(evidence["note"])

def settle(cfg, evidence, what):
    """The one verification rule: any disproved row is uncertain, and so is a write with no
    row proved; otherwise it passed."""
    mismatches = dict.fromkeys(row["field"] for row in evidence["changes"]
                               if row["match"] is False)
    if mismatches:
        uncertain(cfg, evidence, "%s did not match requested field(s): %s"
                  % (what, ", ".join(mismatches)))
    if not any(row["match"] is True for row in evidence["changes"]):
        uncertain(cfg, evidence, UNVERIFIABLE)
    evidence["verification"] = "passed"
    emit(cfg, evidence)

def send_write(cfg, verb, path, body=None):
    """Send the confirmed write. A 4xx is Canvas answering that it did not apply the change,
    which stays an ordinary refusal; a timeout, a transport failure or a 5xx may have applied
    it, so the outcome is uncertain and is recorded as evidence rather than reported as
    "nothing was sent"."""
    try:
        return send_request(cfg, verb, path, body)
    except RequestFailure as err:
        if isinstance(err.status, int) and 400 <= err.status < 500:
            raise
        uncertain(cfg, write_evidence(cfg, verb, path, None, body=body),
                  "the write itself failed and may or may not have been applied: %s" % err)

def next_link(headers, host):
    """Canvas paginates lists with a Link header. Return the rel="next" URL's path and query,
    pinned to the host, or None. Raises GuardError if that link leaves the pinned host.
    Nothing is followed automatically."""
    link = headers.get("Link") or headers.get("link") or ""
    match = re.search(r'<([^>]+)>\s*;\s*rel="?next"?', link)
    if not match:
        return None
    parsed = urllib.parse.urlsplit(match.group(1))
    if parsed.netloc != host:
        raise GuardError("next-page link points off the pinned host: %r" % parsed.netloc)
    return parsed.path + (("?" + parsed.query) if parsed.query else "")

LOG_VALUE_CHARS = 200          # per logged value; stdout evidence always carries the whole value

def cap_logged(value):
    """The audit copy of a value. Rubric comments are instructor free text about a named
    student, and the log is append-only and long-lived: keep enough to recognise the value and
    no more. Numbers, short strings and None pass through; dicts and lists recurse."""
    if isinstance(value, str):
        return value if len(value) <= LOG_VALUE_CHARS else value[:LOG_VALUE_CHARS] + "...[truncated]"
    if isinstance(value, dict):
        return dict((k, cap_logged(v)) for k, v in value.items())
    if isinstance(value, list):
        return [cap_logged(v) for v in value]
    return value

def logged_changes(rows):
    """The changes rows as the log records them: requested, before and after each capped."""
    if not rows:
        return rows
    return [dict(row, requested=cap_logged(row.get("requested")),
                 before=cap_logged(row.get("before")), after=cap_logged(row.get("after")))
            for row in rows]

def emit(cfg, ev):
    """Render the evidence. A write also records a short form of it (before/after) in the log;
    a read is already there as its own single line, and a download as its own pair."""
    if ev.get("verb") not in READ_VERBS:
        log_event(cfg.log_path, {"event": "evidence", "verb": ev.get("verb"),
                                 "note": ev.get("note"), "path": ev.get("path"),
                                 "status": ev.get("status"),
                                 "confirmation": ev.get("confirmation"),
                                 "verification": ev.get("verification"),
                                 "target": ev.get("target"), "changes": logged_changes(ev.get("changes"))})
    if cfg.out == "json":
        # Sort only the evidence's own top-level keys, for a stable diff; a nested "object" or
        # "items" keeps the order project() built, which --fields promises to preserve. A dry
        # run folds in the exact request it did not send, so stdout is still one JSON object.
        if cfg.dry_run:
            ev = dict(ev, **(cfg.dry_run_request or {}))
        print(json.dumps(dict(sorted(ev.items())), separators=(",", ":"), default=str))
        return
    for key in ("verb", "path", "url", "confirmation", "status", "verification", "note",
                "count", "pages", "next"):
        if ev.get(key) is not None:
            print("%-14s %s" % (key + ":", ev[key]))
    if ev.get("target"):
        print("%-14s %s" % ("target:", json.dumps(ev["target"], sort_keys=True)))
    for row in ev.get("changes") or []:
        label = row["field"]
        if row.get("read_field") and row["read_field"] != row["field"]:
            label += " (read %s)" % row["read_field"]
        print("  %-22s %s -> %s   (requested %s, match: %s)"
              % (label, json.dumps(row["before"], default=str),
                 json.dumps(row["after"], default=str),
                 json.dumps(row["requested"], default=str), row["match"]))
    if ev.get("body") is not None:
        print("%-14s %s" % ("body:", json.dumps(ev["body"], sort_keys=True)))
    for item in ev.get("items") or []:
        print("  " + json.dumps(item, default=str)[:200])
    if ev.get("object") is not None:
        print("object:")
        for key in ev["object"]:
            print("  %-22s %s" % (key, json.dumps(ev["object"][key], default=str)[:120]))

# ------------------------------------------------------------------------------------- verbs
def field_value(obj, dotted):
    """Resolve one dot-path in a Canvas object. A missing or non-object step is null."""
    value = obj
    for part in dotted.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value

def parse_fields(raw):
    """Validate --fields once, before any request. Absent (None) means no projection at all; an
    explicitly given empty or blank list is an agent's string-join mistake, not "no projection",
    so it is refused just like a garbled one."""
    if raw is None:
        return None
    wanted = [name.strip() for name in raw.split(",") if name.strip()]
    if not wanted:
        raise GuardError("--fields was empty; name at least one field, for example --fields id")
    return wanted

def project(data, fields):
    """Project a Canvas list or object to the parsed dot-paths, in the order asked for.
    A field Canvas did not return is present and null, never dropped."""
    if fields is None:
        return data
    if isinstance(data, list):
        return [dict((name, field_value(item, name)) for name in fields) for item in data]
    if isinstance(data, dict):
        return dict((name, field_value(data, name)) for name in fields)
    return data

def do_get(cfg, path, body):
    """GET one Canvas path, projected to --fields when asked."""
    if cfg.all_pages and not cfg.dry_run:
        return do_get_all_pages(cfg, path)
    resp = send_request(cfg, "GET", path)
    ev = {"verb": "GET", "path": normalise_path(path), "url": canvas_url(cfg.host, path),
          "status": resp["status"] if resp else None}
    data = resp["data"] if resp else None
    if resp and cfg.list_key:     # a list Canvas wraps in one key ({"quiz_submissions": [...]})
        data = data.get(cfg.list_key) if isinstance(data, dict) else None
        if not isinstance(data, list):
            raise GuardError("Canvas returned no list under %r at %s" % (cfg.list_key, ev["path"]))
    if resp and isinstance(data, list):
        count = len(data)
        ev["note"] = "%d item%s returned" % (count, "" if count == 1 else "s")
        ev["items"] = project(data, cfg.fields)
        try:
            ev["next"] = next_link(resp["headers"], cfg.host)
        except GuardError as err:     # named apart, so a caller walking pages cannot take it for the end
            ev["next"], ev["note"], ev["next_error"] = None, ev["note"] + "; " + str(err), str(err)
    elif resp:
        # Text output stays compact for a person; JSON, and anything the caller narrowed with
        # --fields, is complete.
        obj = project(resp["data"], cfg.fields)
        ev["object"] = obj if (cfg.out == "json" or cfg.fields) else summarise(obj)
    emit(cfg, ev)

def do_get_all_pages(cfg, path):
    """GET every rel="next" page on the pinned host and return one concatenated list.

    Two things bound the walk: a page it has already read is a loop, and PAGE_CAP pages is as
    far as it goes. (canvas-cli's GetAllPages makes the same two checks.)"""
    first = normalise_path(path)
    items, pages, status = read_all_pages(cfg, path, cfg.list_key)
    emit(cfg, {"verb": "GET", "path": first, "url": canvas_url(cfg.host, path),
               "status": status, "count": len(items), "pages": pages,
               "note": "%d item%s from %d page%s" % (len(items), "" if len(items) == 1 else "s",
                                                     pages, "" if pages == 1 else "s"),
               "items": project(items, cfg.fields)})

def read_all_pages(cfg, path, envelope=None):
    """The pages behind do_get_all_pages: (items, pages, last status), bounded the same way.
    A list Canvas wraps in one key ({"quiz_submissions": [...]}) is read inside envelope."""
    first, current = normalise_path(path), path
    seen, items, pages, status = set(), [], 0, None
    while current:
        normalised = normalise_path(current)
        if normalised in seen:
            raise GuardError("pagination loop detected at %s" % normalised)
        seen.add(normalised)
        if pages >= PAGE_CAP:
            raise GuardError("refusing to follow more than %d pages of %s; stopped before %s; "
                             "narrow the query with per_page or a filter"
                             % (PAGE_CAP, first, normalised))
        resp = send_request(cfg, "GET", current)
        data = resp["data"] if not envelope else \
            resp["data"].get(envelope) if isinstance(resp["data"], dict) else None
        if not isinstance(data, list):
            raise GuardError(("Canvas returned no list under %r at %s" % (envelope, normalised)) if envelope
                             else "--all-pages needs a Canvas list response at %s" % normalised)
        items.extend(data)
        pages, status = pages + 1, resp["status"]
        current = next_link(resp["headers"], cfg.host)
    return items, pages, status

def secure_review_dir(directory=None):
    """Return the user-private persistent review directory without following a link."""
    directory = directory or REVIEW_DIR
    try:
        info = os.lstat(directory)
    except FileNotFoundError:
        os.makedirs(directory, 0o700)
        info = os.lstat(directory)
    except OSError as err:
        raise GuardError("cannot inspect submission review directory: %s" % err)
    if not user_private(info, stat.S_ISDIR):
        raise GuardError("submission review directory must be user-owned mode 0700: %s" % directory)
    return directory

def numeric_id(value, label):
    if not re.fullmatch(r"[0-9]+", str(value)) or int(value) < 1:
        raise GuardError("%s must be a positive Canvas numeric ID" % label)
    return str(value)

def safe_download_suffix(value):
    if not re.fullmatch(r"\.[A-Za-z0-9]{1,16}", value or ""):
        raise GuardError("download suffix must be a simple extension of at most 16 letters or digits")
    return value.lower()

def submission_download_url(cfg, path, field, kind):
    """Resolve a Canvas-issued file URL through the authenticated, pinned API request path:
    File.url, or the submission-authorized temporary URL after File.url delivery fails."""
    response = send_request(cfg, "GET", path)
    size = (response.get("data") or {}).get("size")
    if isinstance(size, int) and not isinstance(size, bool) and size > MAX_DOWNLOAD_BYTES:
        raise GuardError("submitted attachment is %d MiB, over the %d MiB review limit; nothing "
                         "was downloaded" % (size // (1024 * 1024), MAX_DOWNLOAD_BYTES // (1024 * 1024)))
    file_url = (response.get("data") or {}).get(field)
    https_parts(file_url, "Canvas did not return a usable HTTPS submission %s URL" % kind)
    return file_url

def do_download_submission_file(cfg, course_id, file_id, submission_id, suffix):
    """Download one Canvas-authorized submission attachment, never forwarding the token."""
    course_id = numeric_id(course_id, "course ID")
    file_id, submission_id = numeric_id(file_id, "file ID"), numeric_id(submission_id, "submission ID")
    suffix = safe_download_suffix(suffix)
    # First match canvas-cli: resolve File.url through Canvas's pinned API, then make a separate
    # bearer-free GET. Only after that delivery chain returns a 5xx twice, try Canvas's
    # submission-authorized public_url once. URLs are never printed or logged.
    directory = secure_review_dir(getattr(cfg, "review_dir", None))
    file_path = "files/%s" % file_id
    public_path = "files/%s/public_url?submission_id=%s" % (file_id, submission_id)
    attempts = (("file-url", lambda: submission_download_url(cfg, file_path, "url", "download"), 1),
                ("file-url", lambda: submission_download_url(cfg, file_path, "url", "download"), 2),
                ("submission-public-url",
                 lambda: submission_download_url(cfg, public_path, "public_url", "public"), 1))
    for index, (route, resolve_url, attempt) in enumerate(attempts):
        fd, output = tempfile.mkstemp(prefix="canvas-submission-", suffix=suffix, dir=directory)
        digest, total, raw = hashlib.sha256(), 0, None
        redirect_trace = []
        # Which fetch this is; every audit line of this attempt repeats it and adds its outcome.
        line = {"kind": "read", "course_id": course_id, "file_id": file_id,
                "submission_id": submission_id, "attempt": attempt, "download_route": route}
        try:
            file_url = resolve_url()
            log_event(cfg.log_path, dict(line, event="download", confirmation=None))
            request = urllib.request.Request(file_url, method="GET")
            raw = open_attachment_request(request, cfg.host, redirect_trace)
            final_hop = safe_response_hop(raw)
            deadline = time.monotonic() + DOWNLOAD_DEADLINE
            with os.fdopen(fd, "wb") as handle:
                fd = None
                while True:
                    if time.monotonic() > deadline:
                        raise GuardError("submitted attachment took longer than %d minutes to "
                                         "download" % (DOWNLOAD_DEADLINE // 60))
                    chunk = raw.read(1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_DOWNLOAD_BYTES:
                        raise GuardError("submitted attachment exceeds the %d MiB review limit"
                                         % (MAX_DOWNLOAD_BYTES // (1024 * 1024)))
                    digest.update(chunk)
                    handle.write(chunk)
                handle.flush(); os.fsync(handle.fileno())
        except Exception as err:
            if fd is not None:
                os.close(fd)
            try: os.unlink(output)
            except OSError: pass
            failure = safe_download_failure(err)
            transient = failure["http_status"] in (500, 502, 503, 504)
            # One retry of the file URL, then Canvas's submission-authorized public URL.
            next_route = attempts[index + 1][0] if transient and index + 1 < len(attempts) else None
            log_event(cfg.log_path, dict(line, event="download-response", ok=False,
                                         redirect_hops=redirect_trace, next_route=next_route,
                                         will_retry=next_route is not None, **failure))
            if next_route:
                continue
            # Network exceptions can embed an expiring signed URL. Preserve only the exception class.
            status = (" HTTP %s" % failure["http_status"]) if failure["http_status"] else ""
            stage = " after %s redirect(s): %s" % (len(redirect_trace),
                                                     redirect_stage(redirect_trace))
            # This guard's own refusals say why in words and never carry a URL; a network
            # exception's text can carry the signed one, so only ours is repeated.
            reason = (": %s" % err) if isinstance(err, GuardError) else ""
            raise GuardError("submission attachment download failed (%s%s%s)%s" %
                             (failure["error"], status, stage, reason))
        finally:
            if raw is not None:
                raw.close()
        log_event(cfg.log_path, dict(line, event="download-response", ok=True, bytes=total,
                                     redirect_hops=redirect_trace, final_hop=final_hop,
                                     sha256=digest.hexdigest()))
        emit(cfg, {"verb": "DOWNLOAD", "path": "/api/v1/files/%s" % file_id,
                   "note": "submitted attachment saved for local review", "object": {"path": output,
                   "bytes": total, "sha256": digest.hexdigest(), "course_id": int(course_id), "file_id": int(file_id),
                   "submission_id": int(submission_id)}})
        return

def do_update(cfg, method, path, body):
    """PUT/PATCH: read, show the change, confirm, write, read back, print before and after."""
    if not isinstance(body, dict):
        raise GuardError("%s needs a JSON object body: -d '{\"...\": ...}'" % method)
    read_path = update_read_path(path, body)
    before = send_request(cfg, "GET", read_path)
    before_obj = before["data"] if before else None
    refuse_premature_publish(cfg, method, path, body, before_obj)
    lines = ["about to %s %s" % (method, canvas_url(cfg.host, path)), "requested changes:"]
    for row in compare_fields(body, before_obj, None):
        lines.append("  %-22s %s -> %s" % (row["field"], json.dumps(row["before"], default=str),
                                           json.dumps(row["requested"], default=str)))
    cfg.confirmation = confirm(cfg, lines)
    resp = send_write(cfg, method, path, body)
    evidence = write_evidence(cfg, method, path, resp, body=body)
    if cfg.dry_run:
        evidence.update({"changes": compare_fields(body, before_obj, None),
                         "verification": "not-run", "note": "dry run: nothing was sent"})
        emit(cfg, evidence)
        return
    try:
        after = send_request(cfg, "GET", read_path)
    except GuardError as err:                  # RequestFailure (network/HTTP) and a bare
                                                # GuardError (e.g. read_token() on a keychain
                                                # failure, or secure_log_fd() if the audit log's
                                                # ownership/mode changed mid-run) both mean the
                                                # read-back could not happen; the write was
                                                # already sent, so this is uncertain, never a
                                                # refusal.
        evidence["target"] = target_identity(before_obj, resp.get("data") if resp else None)
        uncertain(cfg, evidence, "the write returned, but read-back failed: %s" % err)
    after_obj = after["data"]
    evidence["target"] = target_identity(before_obj, resp.get("data"), after_obj)
    evidence["changes"] = compare_fields(body, before_obj, after_obj)
    settle(cfg, evidence, "read-back")

def created_object_id(data, dotted):
    """The created object's id: one dot-path in the POST response, which must name a plain
    string or number. Anything else cannot be part of a Canvas path."""
    value = field_value(data, dotted)
    if isinstance(value, bool) or not isinstance(value, (str, int)) or not str(value).strip():
        return None
    return urllib.parse.quote(str(value), safe="-._~")

# Creates Canvas serves somewhere other than "<POST path>/<id>" (config/routes.rb in
# instructure/canvas-lms): `resources :group_categories, except: [:index, :create]`,
# `resources :groups`, the singular `get/post/patch "courses/:id/late_policy"`, and a booking,
# whose reservation is a calendar event of its own (`get "calendar_events/:id"`).
# (POST path, anchored) -> where the created object is read; None means the POST path itself.
READ_ELSEWHERE = (
    (re.compile(r"^/api/v1/calendar_events/[0-9]+/reservations(?:/[0-9]+)?$"), "/api/v1/calendar_events/"),
    (re.compile(r"^/api/v1/courses/[^/]+/group_categories$"), "/api/v1/group_categories/"),
    (re.compile(r"^/api/v1/group_categories/[^/]+/groups$"), "/api/v1/groups/"),
    (re.compile(r"^/api/v1/courses/[^/]+/late_policy$"), None),
)

# A booking takes no fields to compare, so what proves it is the reservation itself: a child
# event of the slot, owned by the participant named in the path, and not deleted
# (calendar_events_api_controller.rb#reserve; lib/api/v1/calendar_event.rb: parent_event_id,
# context_code).
RESERVATION = re.compile(r"^/api/v1/calendar_events/([0-9]+)/reservations(?:/([0-9]+))?$")

def reservation_proof(path, body, obj):
    """Evidence rows for a booking's read-back; none for any other create. The participant
    may be named in the path, the body or the query (calendar_events_api_controller.rb
    reads params[:participant_id])."""
    posted, _, query = normalise_path(path).partition("?")
    match = RESERVATION.match(posted)
    if not match or not isinstance(obj, dict):
        return []
    slot, participant = match.groups()
    if participant is None and isinstance(body, dict) and body.get("participant_id") is not None:
        participant = str(body["participant_id"])
    if participant is None:
        participant = (urllib.parse.parse_qs(query).get("participant_id") or [None])[0]
    live = obj.get("workflow_state") != "deleted"
    rows = [{"field": "parent_event_id", "before": None, "after": obj.get("parent_event_id"),
             "requested": int(slot), "match": live and str(obj.get("parent_event_id")) == slot}]
    if participant:
        owners = ("user_" + participant, "group_" + participant)
        rows.append({"field": "context_code", "before": None, "after": obj.get("context_code"),
                     "requested": " or ".join(owners), "match": obj.get("context_code") in owners})
    return rows

# POST courses/:id/pages returns page_id and url but no id; the pages API documents the
# explicit form GET courses/:id/pages/page_id:7 (wiki_pages_api_controller.rb).
PAGE_CREATE = re.compile(r"^/api/v1/courses/[0-9]+/pages$")

def read_target(path):
    """(the POST path without its query, its READ_ELSEWHERE entry or False)."""
    posted = normalise_path(path).split("?")[0]
    return posted, next((where for pattern, where in READ_ELSEWHERE if pattern.match(posted)), False)

def post_read_path(cfg, path, response):
    """Choose the exact object to verify after a create, never following another host. The
    created object is read back beside the path that created it, under the id named by
    --created-id (default: the response's own top-level id), except the creates in
    READ_ELSEWHERE, which Canvas serves at another path (routes.rb, cited there). The read
    path is built only from the POST path and a validated id, never from response URLs. Only
    when that flag was not given and Canvas returned no id does a same-host Location header
    stand in."""
    posted, elsewhere = read_target(path)
    if elsewhere is None:
        return posted
    page = PAGE_CREATE.match(posted) and not cfg.created_id    # a page has page_id and url, no id
    new_id = created_object_id(response["data"], cfg.created_id or ("page_id" if page else "id"))
    if new_id is not None:
        return (elsewhere or posted + ("/page_id:" if page else "/")) + new_id
    if cfg.created_id:
        raise GuardError("the POST response carries no usable %r naming the created object"
                         % cfg.created_id)
    location = response["headers"].get("Location") or response["headers"].get("location")
    if location:
        parsed = urllib.parse.urlsplit(location)
        if parsed.netloc and parsed.netloc != cfg.host:
            raise GuardError("Location header points off the pinned host: %s" % parsed.netloc)
        return parsed.path + (("?" + parsed.query) if parsed.query else "")
    return None

# POST courses/:id/quizzes/:id/extensions answers with no id, and the path has no GET
# (config/routes.rb). Each extension is stored on the student's quiz submission, which the
# quiz's submission list returns under "quiz_submissions" with extra_attempts, extra_time and
# manually_unlocked (quiz_submissions_api_controller.rb#index, lib/api/v1/quiz_submission.rb).
# Canvas sets these values, never adds them, silently takes abs() and caps them, reads
# manually_unlocked as true only for 1, "1", true or "true", and ignores any other key
# (quiz_extension.rb), so a value it would change and a key it would ignore are refused: one
# proved value must never carry a request Canvas dropped. extend_from_now and
# extend_from_end_at move end_at only on an extendable attempt and cannot be read back, so they
# go alone, for one student, and end unproved. Reading the list makes Canvas grade the quiz's
# overdue attempts, as it does whenever a teacher lists them (quiz_submissions_api_controller.rb).
QUIZ_EXTENSIONS = re.compile(r"^/api/v1/courses/([^/]+)/quizzes/([^/]+)/extensions$")
EXTENSION_CAPS = {"extra_attempts": 1000, "extra_time": 10080}
EXTENSION_KEYS = ("user_id", "extra_attempts", "extra_time", "manually_unlocked",
                  "extend_from_now", "extend_from_end_at")
WHOLE = re.compile(r"^[1-9][0-9]*\Z")

def quiz_extensions(path, body):
    """The checked extension list of a quiz-extension POST; None for any other POST."""
    if not QUIZ_EXTENSIONS.match(read_target(path)[0]):
        return None
    items = body.get("quiz_extensions") if isinstance(body, dict) else None
    if not isinstance(items, list) or not items or not all(
            isinstance(item, dict) and item.get("user_id") is not None and len(item) > 1
            for item in items):
        raise GuardError('a quiz extension needs {"quiz_extensions": [{"user_id": N, '
                         '"extra_time": MINUTES, ...}]}, each naming something to change')
    unknown = sorted(set(key for item in items for key in item) - set(EXTENSION_KEYS))
    if unknown:
        raise GuardError("Canvas ignores %s in a quiz extension; send only %s"
                         % (", ".join(unknown), ", ".join(EXTENSION_KEYS)))
    users = [str(item["user_id"]) for item in items]
    if not all(WHOLE.match(user) for user in users):
        raise GuardError("each user_id must be a Canvas user id written as a plain number")
    if len(set(users)) != len(users):
        raise GuardError("each student may appear only once in quiz_extensions")
    timed = [key for item in items for key in item if key.startswith("extend_from_")]
    if timed and (len(items) > 1 or len(items[0]) > 2):
        raise GuardError("%s cannot be read back, so it goes alone, for one student"
                         % timed[0])
    for item in items:
        if not isinstance(item.get("manually_unlocked", False), bool):
            raise GuardError("manually_unlocked must be true or false")
        for key, cap in EXTENSION_CAPS.items():
            value = item.get(key, 0)
            whole = (isinstance(value, int) and not isinstance(value, bool)) or \
                (isinstance(value, str) and re.match(r"^[0-9]+\Z", value))
            if not whole or not 0 <= int(value) <= cap:
                raise GuardError("%s must be a whole number from 0 to %d: Canvas would store "
                                 "a different value without saying so" % (key, cap))
    return items

def extension_rows(items, submissions):
    """Evidence rows for each requested extension value, read from the student's quiz
    submission; a student with no quiz submission there disproves every value."""
    by_user = dict((str(sub.get("user_id")), sub) for sub in submissions if isinstance(sub, dict))
    rows = []
    for item in items:
        got = by_user.get(str(item["user_id"]))
        for key in sorted(key for key in item if key != "user_id"):
            exposed = got is not None and key in got
            rows.append({"field": "%s for user %s" % (key, item["user_id"]),
                         "read_field": "quiz_submissions", "requested": item[key],
                         "before": None, "after": got.get(key) if got else None,
                         "match": matches(item[key], got[key], key) if exposed
                                  else (False if got is None else None)})
    return rows

def do_post(cfg, path, body):
    """POST: nothing exists before, so show the body, confirm, write, read the new object."""
    if body is None:
        raise GuardError("post needs a JSON body: -d '{\"...\": ...}'")
    refuse_premature_publish(cfg, "POST", path, body)
    extensions = quiz_extensions(path, body)
    if cfg.created_id and (read_target(path)[1] is None or extensions is not None):
        raise GuardError("--created-id does not apply: %s creates no object with an id"
                         % normalise_path(path))
    cfg.confirmation = confirm(cfg, [
        "about to POST %s" % canvas_url(cfg.host, path), "request body:",
        "  " + json.dumps(body, sort_keys=True),
        "each student's quiz submission is read back afterwards" if extensions is not None
        else "nothing exists before a POST; the created object is read back afterwards"])
    resp = send_write(cfg, "POST", path, body)
    evidence = write_evidence(cfg, "POST", path, resp, body=body)
    if cfg.dry_run:
        evidence.update({"verification": "not-run", "note": "dry run: nothing was sent"})
        emit(cfg, evidence)
        return
    if extensions is not None:
        read_path = "/api/v1/courses/%s/quizzes/%s/submissions?per_page=100" \
            % QUIZ_EXTENSIONS.match(read_target(path)[0]).groups()
        try:
            submissions = read_all_pages(cfg, read_path, "quiz_submissions")[0]
        except GuardError as err:
            uncertain(cfg, evidence, "the extensions were sent, but read-back at %s failed: %s"
                      % (read_path, err))
        evidence["changes"] = extension_rows(extensions, submissions)
        return settle(cfg, evidence, "quiz submission")
    try:
        read_path = post_read_path(cfg, path, resp)
    except GuardError as err:
        uncertain(cfg, evidence, str(err))
    if not read_path:
        uncertain(cfg, evidence, "Canvas returned neither an id nor a usable Location header; "
                  "the created object could not be read back")
    try:
        back = send_request(cfg, "GET", read_path)
    except GuardError as err:                 # RequestFailure (a network/HTTP failure) and a
                                                # bare GuardError (read_path itself refused, e.g.
                                                # a created id that could not be percent-encoded
                                                # back into a legal path) are both a read-back
                                                # that could not happen - the write was already
                                                # sent, so this is uncertain, never a refusal.
        evidence["target"] = target_identity(resp.get("data"))
        uncertain(cfg, evidence, "the create returned, but read-back at %s failed: %s"
                  % (read_path, err))
    created = summarise(back["data"])
    if created is None:
        uncertain(cfg, evidence, "read-back at %s was not a Canvas object" % read_path)
    if cfg.out == "json":       # complete, as GET is: the caller needs fields such as the new id
        created = back["data"]
    evidence.update({"object": created, "target": target_identity(resp["data"], back["data"]),
                     "changes": compare_fields(body, None, back["data"])
                                + reservation_proof(path, body, back["data"])})
    settle(cfg, evidence, "created object")

# Two deletes Canvas proves another way (instructure/canvas-lms, source):
#   * A deleted appointment group can be read by no one: manage needs !deleted?, and a
#     participant's read needs active? (app/models/appointment_group.rb set_policy), so its
#     read-back is a 403. A 403 alone could be lost access, so it passes only beside the
#     DELETE's own answer, the group's JSON marked deleted (appointment_groups_controller.rb).
#   * A deleted classic quiz still answers show (filters/quizzes.rb#require_quiz uses
#     quizzes.find, no active scope) with no workflow_state; the course's quiz list uses
#     quizzes.active (quizzes_api_controller.rb#index), so absence there is the proof.
APPOINTMENT_GROUP = re.compile(r"^/api/v1/appointment_groups/([0-9]+)$")
DELETED_QUIZ = re.compile(r"^/api/v1/courses/([0-9]+)/quizzes/([0-9]+)$")

def deleted_appointment_group(path, resp):
    """The DELETE answered with this very group, marked deleted."""
    match = APPOINTMENT_GROUP.match(normalise_path(path).split("?")[0])
    data = resp.get("data") if isinstance(resp, dict) else None
    return bool(match and isinstance(data, dict) and data.get("workflow_state") == "deleted"
                and str(data.get("id")) == match.group(1))

def do_delete(cfg, path, body):
    """DELETE: read first, so the confirmation shows what is about to be destroyed."""
    before = send_request(cfg, "GET", path)
    before_obj = summarise(before["data"]) if before else None
    cfg.confirmation = confirm(cfg, [
        "about to DELETE %s" % canvas_url(cfg.host, path),
        "this object is about to be destroyed:",
        "  " + json.dumps(before_obj, sort_keys=True, default=str)])
    resp = send_write(cfg, "DELETE", path, body)
    evidence = write_evidence(cfg, "DELETE", path, resp, object=before_obj,
                              target=target_identity(before["data"] if before else None))
    if cfg.dry_run:
        evidence.update({"verification": "not-run", "note": "dry run: nothing was deleted"})
        emit(cfg, evidence)
        return
    try:
        after = send_request(cfg, "GET", path)
    except GuardError as err:                  # as in do_update: RequestFailure and a bare
                                                # GuardError both mean the read-back could not
                                                # happen. A bare GuardError has no .status - use
                                                # getattr so the 404-means-gone check below never
                                                # raises AttributeError on one.
        if getattr(err, "status", None) == 404:
            evidence.update({"verification": "passed", "note": "read-back after delete: 404 gone"})
            emit(cfg, evidence)
            return
        if getattr(err, "status", None) == 403 and deleted_appointment_group(path, resp):
            evidence.update({"verification": "passed", "note": "read-back after delete: the "
                             "appointment group answered as deleted, and a deleted group can be "
                             "read by no one (403)"})
            emit(cfg, evidence)
            return
        uncertain(cfg, evidence, "the delete returned, but read-back failed with %s" % err)
    # Canvas soft-deletes quizzes, assignments, pages and more: the object still reads back,
    # marked deleted. That is the deletion, proved; only a live object is uncertain.
    after_obj = after["data"] if after and isinstance(after.get("data"), dict) else {}
    if after_obj.get("workflow_state") == "deleted" or after_obj.get("deleted_at"):
        evidence.update({"verification": "passed",
                         "note": "read-back after delete: object marked deleted"})
        emit(cfg, evidence)
        return
    quiz = DELETED_QUIZ.match(normalise_path(path).split("?")[0])
    shown = after_obj.get("id")
    if (quiz and "workflow_state" not in after_obj and "deleted_at" not in after_obj
            and shown is not None and str(shown) == str(int(quiz.group(2)))):
        # the list is compared with the id Canvas showed, not the path's spelling of it
        try:
            listed, _, _ = read_all_pages(cfg, "courses/%s/quizzes?per_page=100" % quiz.group(1))
        except GuardError as err:
            uncertain(cfg, evidence, "the quiz still answers show, and the course's quiz list "
                                     "could not be read to confirm it is gone: %s" % err)
        if not any(isinstance(item, dict) and str(item.get("id")) == str(shown)
                   for item in listed):
            evidence.update({"verification": "passed", "note": "read-back after delete: the "
                             "quiz still answers show, but is gone from the course's quiz list"})
            emit(cfg, evidence)
            return
    uncertain(cfg, evidence, "read-back after delete still returned the object, not marked "
                             "deleted (workflow_state %r)" % after_obj.get("workflow_state"))

def do_post_policy(cfg, course_id, assignment_id, policy):
    """Set one assignment's grade post policy through Canvas's GraphQL mutation, the only route
    that writes it. manual hides new grades and rubric assessments from students until the
    instructor posts them; automatic shows a grade as it is entered. Pre-read and read-back
    are the REST assignment object, whose post_manually the serializer exposes unconditionally
    (source: lib/api/v1/assignment.rb:511)."""
    course_id = numeric_id(course_id, "course id")
    assignment_id = numeric_id(assignment_id, "assignment id")
    want = policy == "manual"
    read_path = "courses/%s/assignments/%s" % (course_id, assignment_id)
    before = send_request(cfg, "GET", read_path)
    before_obj = before["data"] if before and isinstance(before.get("data"), dict) else {}
    lines = ["about to set the post policy of assignment %s (%s) to %s"
             % (assignment_id, before_obj.get("name"), policy),
             "  %-22s %s -> %s" % ("post_manually", json.dumps(before_obj.get("post_manually")),
                                   json.dumps(want))]
    cfg.confirmation = confirm(cfg, lines)
    body = {"query": POST_POLICY_MUTATION, "variables": {"id": assignment_id, "manual": want}}
    evidence = {"verb": "POST-POLICY", "path": GRAPHQL_PATH,
                "url": canvas_url(cfg.host, GRAPHQL_PATH, graphql=True),
                "confirmation": cfg.confirmation, "status": None,
                "target": {"course_id": course_id, "assignment_id": assignment_id,
                           "assignment_name": before_obj.get("name")}}
    row = {"field": "post_manually", "read_field": "post_manually", "requested": want,
           "before": before_obj.get("post_manually"), "after": None, "match": None}
    if cfg.dry_run:
        send_request(cfg, "POST", GRAPHQL_PATH, body, graphql=True)   # records the request only
        evidence.update({"changes": [row], "verification": "not-run",
                         "note": "dry run: nothing was sent"})
        emit(cfg, evidence)
        return
    try:
        resp = send_request(cfg, "POST", GRAPHQL_PATH, body, graphql=True)
    except RequestFailure as err:
        if isinstance(err.status, int) and 400 <= err.status < 500:
            raise
        uncertain(cfg, evidence,
                  "the write itself failed and may or may not have been applied: %s" % err)
    evidence["status"] = resp["status"]
    data = resp["data"] if isinstance(resp.get("data"), dict) else {}
    if data.get("errors"):
        # GraphQL answers a refusal as HTTP 200 with an errors array (anonymous or moderated
        # assignment, a missing manage_grades right): Canvas applied nothing. A refusal record,
        # like every other policy refusal in this file, then exit 2.
        messages = "; ".join(str(e.get("message", e)) if isinstance(e, dict) else str(e)
                             for e in data["errors"])
        log_event(cfg.log_path, {"event": "refusal", "verb": "POST-POLICY", "kind": "write",
                                 "path": GRAPHQL_PATH, "confirmation": "refused-by-canvas"})
        raise GuardError("Canvas refused the post-policy change and applied nothing: %s" % messages)
    try:
        after = send_request(cfg, "GET", read_path)
    except GuardError as err:
        uncertain(cfg, evidence, "the write returned, but read-back failed: %s" % err)
    after_obj = after["data"] if isinstance(after.get("data"), dict) else {}
    got = after_obj.get("post_manually")
    row.update({"after": got, "match": (got == want) if isinstance(got, bool) else None})
    evidence["changes"] = [row]
    if row["match"] is False:
        uncertain(cfg, evidence, "read-back did not match requested field(s): post_manually")
    if row["match"] is None:
        uncertain(cfg, evidence, UNVERIFIABLE)
    evidence["verification"] = "passed"
    emit(cfg, evidence)

def do_hide_grades(cfg, course_id, assignment_id, student_ids):
    """Hide the posted grades of up to 50 named students on one assignment, through Canvas's
    GraphQL mutation, the only route that hides a grade. Pre-read and read-back are the REST
    submissions list; the hide is done when every named student's posted_at is null."""
    course_id = numeric_id(course_id, "course id")
    assignment_id = numeric_id(assignment_id, "assignment id")
    students = [numeric_id(student, "student id") for student in student_ids]
    if not students or len(students) > MAX_HIDE_STUDENTS or len(set(students)) != len(students):
        raise GuardError("hide-grades takes 1-%d distinct --student-id values" % MAX_HIDE_STUDENTS)
    read_path = ("courses/%s/students/submissions?assignment_ids[]=%s&%s&per_page=100"
                 % (course_id, assignment_id, "&".join("student_ids[]=" + s for s in students)))

    def posted():
        resp = send_request(cfg, "GET", read_path)
        rows = resp["data"] if resp and isinstance(resp.get("data"), list) else []
        found = {str(r.get("user_id")): r for r in rows if isinstance(r, dict)}
        return {s: (found[s].get("posted_at") if "posted_at" in found.get(s, {}) else "absent")
                for s in students}

    before = posted() if not cfg.dry_run else {s: "not read in a dry run" for s in students}
    lines = ["about to hide the grades of %d student(s) on assignment %s"
             % (len(students), assignment_id)]
    lines += ["  %-22s %s -> null" % ("posted_at " + s, json.dumps(before[s])) for s in students]
    cfg.confirmation = confirm(cfg, lines)
    body = {"query": HIDE_GRADES_MUTATION, "variables": {"id": assignment_id, "students": students}}
    evidence = {"verb": "HIDE-GRADES", "path": GRAPHQL_PATH,
                "url": canvas_url(cfg.host, GRAPHQL_PATH, graphql=True),
                "confirmation": cfg.confirmation, "status": None,
                "target": {"course_id": course_id, "assignment_id": assignment_id,
                           "student_ids": students}}
    rows = [{"field": "posted_at", "read_field": "posted_at (student %s)" % s, "requested": None,
             "before": before[s], "after": None, "match": None} for s in students]
    if cfg.dry_run:
        send_request(cfg, "POST", GRAPHQL_PATH, body, graphql=True)   # records the request only
        evidence.update({"changes": rows, "verification": "not-run",
                         "note": "dry run: nothing was sent"})
        emit(cfg, evidence)
        return
    try:
        resp = send_request(cfg, "POST", GRAPHQL_PATH, body, graphql=True)
    except RequestFailure as err:
        if isinstance(err.status, int) and 400 <= err.status < 500:
            raise
        uncertain(cfg, evidence,
                  "the write itself failed and may or may not have been applied: %s" % err)
    evidence["status"] = resp["status"]
    data = resp["data"] if isinstance(resp.get("data"), dict) else {}
    if data.get("errors"):
        messages = "; ".join(str(e.get("message", e)) if isinstance(e, dict) else str(e)
                             for e in data["errors"])
        log_event(cfg.log_path, {"event": "refusal", "verb": "HIDE-GRADES", "kind": "write",
                                 "path": GRAPHQL_PATH, "confirmation": "refused-by-canvas"})
        raise GuardError("Canvas refused to hide the grades and applied nothing: %s" % messages)
    for wait in HIDE_WAITS + (None,):
        try:
            after = posted()
        except GuardError as err:
            uncertain(cfg, evidence, "the hide was sent, but read-back failed: %s" % err)
        if all(after[s] is None for s in students) or wait is None:
            break
        time.sleep(wait)                     # Canvas's hide job has not finished yet
    for row, s in zip(rows, students):
        got = after[s]
        row.update({"after": None if got == "absent" else got,
                    "match": None if got == "absent" else got is None})
    evidence["changes"] = rows
    if any(row["match"] is False for row in rows):
        uncertain(cfg, evidence, "read-back still shows a posted grade for student(s) %s"
                  % ", ".join(s for row, s in zip(rows, students) if row["match"] is False))
    if any(row["match"] is None for row in rows):
        uncertain(cfg, evidence, "read-back did not return posted_at for every named student")
    evidence["verification"] = "passed"
    emit(cfg, evidence)

RETENTION_DAYS = 180           # the pilot default, documented in SKILL.md; never automatic

def prune_filter(raw, cutoff):
    """Split raw JSONL bytes into (kept lines, dropped count) by the retention rule: a line
    whose timestamp cannot be read is always kept, never silently discarded."""
    kept, dropped = [], 0
    for line in raw.splitlines(keepends=True):
        if not line.strip():
            continue
        try:
            stamp = json.loads(line)["timestamp"]
            when = datetime.datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=datetime.timezone.utc)
        except (ValueError, TypeError, KeyError):
            kept.append(line)                   # unreadable: kept, never silently discarded
            continue
        if when >= cutoff:
            kept.append(line)
        else:
            dropped += 1
    return kept, dropped

def do_audit_prune(cfg, days):
    """Rewrite the audit log keeping only records newer than the cutoff. The same ownership and
    mode gate applies on the way in, the replacement is written privately and moved into place,
    and the file is never deleted. A line whose timestamp cannot be read is always kept.

    Two Codex sessions running concurrently is Task 4's own design assumption, so a record
    another guard appends while this one is reading, filtering and writing must not just vanish:
    the byte offset the first read stopped at is kept, and just before the atomic swap the log
    is read again from that offset and anything new is carried into the replacement. A short
    window between that second read and os.replace remains - see docs/IT-REVIEW.md."""
    if days < 1:
        raise GuardError("--older-than must be at least 1 day")
    os.close(secure_log_fd(cfg.log_path))       # the ownership and mode gate, before reading
    cutoff = (datetime.datetime.now(datetime.timezone.utc)
              - datetime.timedelta(days=days))
    with open(cfg.log_path, "rb") as handle:
        first_pass = handle.read()
        offset = handle.tell()
    kept, dropped = prune_filter(first_pass, cutoff)
    if kept and not kept[-1].endswith(b"\n"):
        kept[-1] += b"\n"           # never let the prune's own record land on the same
                                     # physical line as the last kept one (I3)

    temporary = cfg.log_path + ".prune"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(temporary, flags, 0o600)
    except FileExistsError:
        raise GuardError("a previous audit prune left %s in place; an interrupted prune is "
                         "never resumed or cleaned up automatically, so retention has silently "
                         "stopped - inspect that file, then remove it by hand before running "
                         "prune again" % temporary)
    try:
        write_all(fd, b"".join(kept), "audit prune")
        os.fsync(fd)
    finally:
        os.close(fd)

    # A concurrent guard may have appended a record while the rewrite above ran; carry it into
    # the replacement rather than losing it in the os.replace below.
    with open(cfg.log_path, "rb") as handle:
        handle.seek(offset)
        late = handle.read()
    if late.strip():
        late_kept, late_dropped = prune_filter(late, cutoff)
        if late_kept and not late_kept[-1].endswith(b"\n"):
            late_kept[-1] += b"\n"
        if late_kept:
            fd = os.open(temporary, os.O_WRONLY | os.O_APPEND)
            try:
                write_all(fd, b"".join(late_kept), "audit prune (late record)")
                os.fsync(fd)
            finally:
                os.close(fd)
            kept.extend(late_kept)
        dropped += late_dropped

    os.replace(temporary, cfg.log_path)
    log_event(cfg.log_path, {"event": "audit-prune", "older_than_days": days,
                             "records_kept": len(kept), "records_dropped": dropped})
    emit(cfg, {"verb": "AUDIT", "path": cfg.log_path,
               "note": "audit records older than %d days removed" % days,
               "object": {"records_kept": len(kept), "records_dropped": dropped}})

VERBS = {"get": do_get, "post": do_post, "delete": do_delete,
         "put": lambda c, p, b: do_update(c, "PUT", p, b),
         "patch": lambda c, p, b: do_update(c, "PATCH", p, b)}

# ---------------------------------------------------------------------------------- argparse
def default_output():
    """A person at a terminal gets the compact text summary; anything else - an agent, a pipe,
    a Specialized Function - gets complete JSON without having to remember a flag."""
    return "text" if sys.stdout.isatty() else "json"

def make_config(args):
    """What send_request needs. confirmation is set by confirm() before any write. --fields is
    parsed and validated here, before any request is made. --created-id exists on the post
    subcommand only, so every other verb reaches this with none."""
    configured = read_config()
    log_path, review_dir = DEFAULT_LOG, REVIEW_DIR
    if configured["gateway"]:
        identity, group = gateway_caller()
        groups = os.path.join(os.path.dirname(DEFAULT_LOG), "groups")
        private_dir(os.path.dirname(groups))
        private_dir(groups)
        group_dir = os.path.join(groups, group)
        log_path, review_dir = os.path.join(group_dir, "audit.jsonl"), os.path.join(group_dir, "review")
        os.close(secure_log_fd(log_path))   # the group's folder exists, private, before anything
        urllib.request.install_opener(gateway_opener(configured["gateway"], identity))
    elif GATEWAY_IDENTITY_ENV in os.environ or GATEWAY_GROUP_ENV in os.environ:
        raise GuardError("%s or %s is set but gateway mode is off in %s; refusing rather than "
                         "use this account's own token" % (GATEWAY_IDENTITY_ENV, GATEWAY_GROUP_ENV,
                                                          CONFIG_PATH))
    return argparse.Namespace(host=configured["host"], profile=configured["profile"],
                              gateway=configured["gateway"], review_dir=review_dir,
                              out=args.output or default_output(), log_path=log_path,
                              dry_run=args.dry_run, all_pages=args.all_pages,
                              fields=parse_fields(args.fields), yes=args.yes, confirmation=None,
                              created_id=getattr(args, "created_id", None),
                              list_key=list_key(getattr(args, "list_key", None)),
                              dry_run_request=None, draft=False)

def list_key(value):
    if value is not None and not value:
        raise GuardError("--list-key needs the key Canvas wraps the list in, e.g. quiz_submissions")
    return value

def read_config():
    """Read the fixed config after checking that untrusted users cannot modify it."""
    parent = os.path.dirname(CONFIG_PATH)
    try:
        parent_info = os.lstat(parent)
        info = os.lstat(CONFIG_PATH)
    except OSError:
        raise GuardError("no Canvas configuration at %s; run the reviewed installer with --host"
                         % CONFIG_PATH)
    if (not stat.S_ISDIR(parent_info.st_mode) or stat.S_ISLNK(parent_info.st_mode)
            or parent_info.st_uid not in (0, os.getuid()) or (parent_info.st_mode & 0o022)):
        raise GuardError("Canvas configuration directory must be a real directory owned by root "
                         "or the current user and not writable by group or others: %s" % parent)
    if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
        raise GuardError("Canvas configuration must be a regular file, not a link: %s" % CONFIG_PATH)
    if CONFIG_PATH == INSTALLED_CONFIG_PATH:    # the installed path: trusted_path is the one rule
        trusted_path(CONFIG_PATH, "the Canvas configuration")
    elif info.st_uid not in (0, os.getuid()) or (info.st_mode & 0o022):
        raise GuardError("Canvas configuration must be owned by root or the current user and "
                         "not writable by group or others: %s" % CONFIG_PATH)
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(CONFIG_PATH, flags)
        opened = os.fstat(fd)
        if (not stat.S_ISREG(opened.st_mode) or opened.st_uid != info.st_uid
                or opened.st_dev != info.st_dev or opened.st_ino != info.st_ino
                or opened.st_mode & 0o022):
            os.close(fd)
            raise GuardError("Canvas configuration changed during validation: %s" % CONFIG_PATH)
        with os.fdopen(fd) as handle:
            configured = json.load(handle)
    except (OSError, ValueError) as err:
        raise GuardError("cannot read Canvas configuration %s: %s" % (CONFIG_PATH, err))
    if not isinstance(configured, dict):
        raise GuardError("Canvas configuration must be a JSON object: %s" % CONFIG_PATH)
    host = configured.get("host")
    canvas_url(host, "courses")                 # validate without reading a token or networking
    profile = configured.get("profile", "level-1")
    if profile not in ("level-1", "level-2"):
        raise GuardError("unsupported policy profile %r" % profile)
    gateway = configured.get("gateway")
    return {"host": host, "profile": profile,
            "gateway": gateway_settings(gateway) if gateway is not None else None}

def build_parser():
    parser = argparse.ArgumentParser(prog="canvas_api_guard.py", description=(
        "Audited passthrough to the Canvas REST API: confirmation, evidence and an "
        "append-only log. It adds no capability the Canvas token did not already have."))
    parser.add_argument("--version", action="version", version=USER_AGENT)
    parser.add_argument("--set-token", action="store_true", help="store a token, then exit")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("path", help="/api/v1/courses/123, api/v1/courses/123 or courses/123")
    common.add_argument("-d", "--data", help="JSON object to send as the request body")
    common.add_argument("--dry-run", action="store_true", help="print the request, send nothing")
    common.add_argument("--yes", action="store_true", help="confirm a write non-interactively")
    common.add_argument("--all-pages", action="store_true",
                        help="get: follow every rel=\"next\" page on the pinned Canvas host")
    common.add_argument("--fields", metavar="FIELD[,FIELD...]",
                        help="get: keep only these dot-separated fields of each object; a "
                             "field Canvas did not return comes back null")
    common.add_argument("-o", "--output", choices=("text", "json"), default=None,
                        help="output format (default: json unless stdout is a terminal)")
    subs = parser.add_subparsers(dest="verb")
    for name in sorted(VERBS):
        verb = subs.add_parser(name, parents=[common], help="%s a Canvas path" % name)
        if name == "get":
            verb.add_argument("--list-key", metavar="KEY",
                              help="read the list Canvas wraps under this key, e.g. "
                                   "quiz_submissions, as a list: its items and next page")
        if name == "post":
            verb.add_argument("--created-id", metavar="FIELD",
                              help="dot-separated field of the POST response naming the created "
                                   "object's id, used to read it back (default: id)")
    method = argparse.ArgumentParser(add_help=False)
    method.add_argument("method", choices=sorted(set(VERBS) - {"get"}))
    draft = subs.add_parser("draft", parents=[method, common],
                            help="write to an UNPUBLISHED quiz, assignment, page or discussion "
                                 "without asking: refused unless the guard can prove no student "
                                 "can see it")
    draft.add_argument("--created-id", metavar="FIELD", help="as for post")
    download = subs.add_parser("download-submission-file", help="download one submitted attachment for local review")
    download.add_argument("--course-id", required=True)
    download.add_argument("--file-id", required=True)
    download.add_argument("--submission-id", required=True)
    download.add_argument("--suffix", default=".bin", help="safe local filename extension, for example .pdf")
    download.add_argument("-o", "--output", choices=("text", "json"), default=None)
    audit = subs.add_parser("audit", help="maintain the local audit log; reaches no network")
    audit_subs = audit.add_subparsers(dest="audit_action", required=True)
    prune = audit_subs.add_parser("prune", help="remove audit records older than --older-than days")
    prune.add_argument("--older-than", type=int, required=True, metavar="DAYS",
                       help="keep records newer than this many days (pilot default: %d)"
                            % RETENTION_DAYS)
    prune.add_argument("-o", "--output", choices=("text", "json"), default=None)
    policy = subs.add_parser("post-policy", help="set one assignment's grade post policy; manual "
                             "hides new grades and rubric assessments until the instructor "
                             "clicks Post grades, automatic shows a grade as it is entered")
    policy.add_argument("--course-id", required=True)
    policy.add_argument("--assignment-id", required=True)
    policy.add_argument("policy", choices=("manual", "automatic"))
    policy.add_argument("--dry-run", action="store_true", help="print the request, send nothing")
    policy.add_argument("--yes", action="store_true", help="confirm the write non-interactively")
    policy.add_argument("-o", "--output", choices=("text", "json"), default=None)
    hide = subs.add_parser("hide-grades", help="hide the posted grades of named students on one "
                           "assignment until the instructor posts them again")
    hide.add_argument("--course-id", required=True)
    hide.add_argument("--assignment-id", required=True)
    hide.add_argument("--student-id", action="append", required=True, dest="student_ids")
    hide.add_argument("--dry-run", action="store_true", help="print the request, send nothing")
    hide.add_argument("--yes", action="store_true", help="confirm the write non-interactively")
    hide.add_argument("-o", "--output", choices=("text", "json"), default=None)
    return parser

def log_scoped_or_percent_refusal(cfg, verb, kind, raw_path):
    """canvas_url() just refused raw_path. refuse_out_of_scope and the % rule are the two
    refusals docs/IT-REVIEW.md presents as a security control, so - like every other policy
    refusal in this file (see refused-no-tty, refused-not-draft) - they must leave exactly one
    refusal record, never a silent exit 2. normalise_path and canvas_url are pure functions with
    no cfg and no log path, so the record is written here instead, at the one place in main()
    that validates args.path before anything else happens.

    Every other normalise_path refusal (an empty path, whitespace, a scheme, a host, '..') stays
    unlogged here, exactly as before: those are a malformed argument, not a scoped or encoded
    path, and the pre-existing test that no log line precedes that refusal must keep holding."""
    body_only = (raw_path or "").strip().split("?", 1)[0]
    if "%" in body_only:
        log_event(cfg.log_path, {"event": "refusal", "verb": verb, "kind": kind,
                                 "path": raw_path, "confirmation": "refused-percent-encoded"})
        return
    try:
        npath = normalise_path(raw_path)
    except GuardError:
        return                          # a different, unlogged malformed-path refusal
    if OUT_OF_SCOPE.match(npath):
        log_event(cfg.log_path, {"event": "refusal", "verb": verb, "kind": kind,
                                 "path": npath, "confirmation": "refused-out-of-scope"})

def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.set_token:
            # A config that exists must read cleanly here too: a broken gateway config refuses.
            if os.path.lexists(CONFIG_PATH) and read_config()["gateway"]:
                raise GuardError("this install uses a credential gateway; it stores no token")
            set_token()
            return 0
        if not args.verb:
            parser.print_help()
            return 2
        if args.verb == "download-submission-file":
            cfg = make_config(argparse.Namespace(output=args.output, dry_run=False,
                                                  yes=False, all_pages=False, fields=None))
            do_download_submission_file(cfg, args.course_id, args.file_id, args.submission_id, args.suffix)
            return 0
        if args.verb == "audit":
            cfg = make_config(argparse.Namespace(output=args.output, dry_run=False,
                                                  yes=False, all_pages=False, fields=None))
            do_audit_prune(cfg, args.older_than)
            return 0
        if args.verb == "post-policy":
            cfg = make_config(argparse.Namespace(output=args.output, dry_run=args.dry_run,
                                                  yes=args.yes, all_pages=False, fields=None))
            refuse_unconfirmed_write(cfg, "POST", "courses/%s/assignments/%s"
                                     % (numeric_id(args.course_id, "course id"),
                                        numeric_id(args.assignment_id, "assignment id")))
            do_post_policy(cfg, args.course_id, args.assignment_id, args.policy)
            return 0
        if args.verb == "hide-grades":
            cfg = make_config(argparse.Namespace(output=args.output, dry_run=args.dry_run,
                                                  yes=args.yes, all_pages=False, fields=None))
            refuse_unconfirmed_write(cfg, "POST", "courses/%s/assignments/%s"
                                     % (numeric_id(args.course_id, "course id"),
                                        numeric_id(args.assignment_id, "assignment id")))
            do_hide_grades(cfg, args.course_id, args.assignment_id, args.student_ids)
            return 0
        body = json.loads(args.data) if args.data else None
        cfg = make_config(args)
        verb_for_log = (args.method if args.verb == "draft" else args.verb).upper()
        try:
            canvas_url(cfg.host, args.path)          # fail before anything else happens
        except GuardError:
            log_scoped_or_percent_refusal(
                cfg, verb_for_log, "write" if verb_for_log in WRITE_METHODS else "read",
                args.path)
            raise
        if args.verb == "draft":
            do_draft(cfg, args.method, args.path, body)
            return 0
        refuse_unconfirmed_write(cfg, args.verb, args.path)
        VERBS[args.verb](cfg, args.path, body)
        return 0
    except VerificationFailure as err:           # the write was sent and could not be proved
        sys.stderr.write("canvas-api-guard: %s\n" % err)
        return 3
    except (GuardError, OSError, ValueError) as err:   # ValueError: an unparseable -d body;
                                                      # OSError: the filesystem refused
        sys.stderr.write("canvas-api-guard: %s\n" % err)
        return 2

if __name__ == "__main__":
    sys.exit(main())
