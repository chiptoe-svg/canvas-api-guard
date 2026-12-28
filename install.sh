#!/bin/sh
# Reviewable Codex-led installer. It performs no authentication and makes no network calls.
#
#   ./install.sh --plan --host school.instructure.com
#   sudo ./install.sh --host school.instructure.com

set -eu

usage() {
    text="usage: $0 [--plan] [--allow-dirty] [--profile api-only|specialized-functions] [--gateway 127.0.0.1:PORT --gateway-ca /path/ca.pem] --host school.instructure.com
       $0 [--plan] --uninstall [--purge-data]
  --plan compares every installed file with the reviewed source (SHA-256; owner and mode for
  root-owned files) and changes nothing.
  It exits 0 when a root-owned file would change (rerun with sudo), 4 when only the Codex
  rules, skills, or settings in the user's home would change (rerun without sudo), 3 when
  nothing needs to change, and 5 when nothing needs to change but the Codex settings need a person.
  --uninstall removes the programs, the config, the Codex rules and skills, and the settings
  block this installer added; the audit log and review downloads stay unless --purge-data;
  the Keychain token item is removed when run as the person (not under sudo), and the token
  itself must then be deleted in Canvas. With --plan it lists all of that and changes nothing."
    if [ "${1:-2}" = 1 ]; then
        echo "$text"
        exit 0
    fi
    echo "$text" >&2
    exit 2
}

PLAN=no
ALLOW_DIRTY=no
UNINSTALL=no
PURGE=no
CANVAS_HOST=
GATEWAY=
GATEWAY_CA=
PROFILE=level-1                         # stable on-disk compatibility key
PROFILE_LABEL="API Only"
while [ "$#" -gt 0 ]; do
    case "$1" in
        --plan) PLAN=yes ;;
        --allow-dirty) ALLOW_DIRTY=yes ;;
        --profile) shift; [ "$#" -gt 0 ] || usage; PROFILE=$1 ;;
        --host) shift; [ "$#" -gt 0 ] || usage; CANVAS_HOST=$1 ;;
        --gateway) shift; [ "$#" -gt 0 ] || usage; GATEWAY=$1 ;;
        --gateway-ca) shift; [ "$#" -gt 0 ] || usage; GATEWAY_CA=$1 ;;
        --uninstall) UNINSTALL=yes ;;
        --purge-data) PURGE=yes ;;
        -h|--help) usage 1 ;;
        *) usage ;;
    esac
    shift
done

case "$PROFILE" in
    api-only|level-1) PROFILE=level-1; PROFILE_LABEL="API Only" ;;
    specialized-functions|level-2) PROFILE=level-2; PROFILE_LABEL="Specialized Functions" ;;
    *) echo "invalid profile: $PROFILE (expected api-only or specialized-functions)" >&2; exit 2 ;;
esac

if [ "$UNINSTALL" != yes ] || [ -n "$CANVAS_HOST" ]; then     # uninstall needs no host
    case "$CANVAS_HOST" in
        ""|*[!A-Za-z0-9.-]*|.*|*..*|*.)
            echo "invalid Canvas host: $CANVAS_HOST" >&2
            exit 2
            ;;
    esac
fi

SRC_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
SCRIPT="$SRC_DIR/canvas_api_guard.py"
RULES="$SRC_DIR/codex/canvas-api-guard.rules"
SKILL="$SRC_DIR/codex/skills/canvas-api-guard/SKILL.md"
LEVEL2_SCRIPT="$SRC_DIR/level2/canvas_api_operations.py"
LEVEL2_SKILL="$SRC_DIR/level2/SKILL.md"
DEST_DIR=/usr/local/libexec
DEST="$DEST_DIR/canvas_api_guard.py"
CONFIG_DIR=/usr/local/etc/canvas-api-guard
CONFIG="$CONFIG_DIR/config.json"
GATEWAY_CA_DEST="$CONFIG_DIR/gateway-ca.pem"

# Gateway mode keeps the token in a local credential gateway instead of the keychain: the guard reads no token
# and a loopback credential gateway adds it. Both flags or neither. With neither, an installed
# gateway is kept, so a routine update can never drop it.
gateway_address_ok() {
    port=${1#127.0.0.1:}
    case "$1" in 127.0.0.1:*) ;; *) return 1 ;; esac
    case "$port" in ""|*[!0-9]*) return 1 ;; esac
    [ "${#port}" -le 5 ] && [ "$port" -ge 1 ] && [ "$port" -le 65535 ]
}
GATEWAY_KEPT=no
GATEWAY_JSON=
if [ "$UNINSTALL" != yes ]; then
    if [ -n "$GATEWAY$GATEWAY_CA" ]; then
        if [ -z "$GATEWAY" ] || [ -z "$GATEWAY_CA" ]; then
            echo "--gateway and --gateway-ca go together" >&2; exit 2
        fi
        gateway_address_ok "$GATEWAY" || { echo "invalid --gateway: $GATEWAY (expected 127.0.0.1:PORT)" >&2; exit 2; }
        if [ ! -f "$GATEWAY_CA" ] || [ -L "$GATEWAY_CA" ]; then
            echo "--gateway-ca must be a regular file: $GATEWAY_CA" >&2; exit 2
        fi
    elif [ -f "$CONFIG" ] && grep -q '"gateway"' "$CONFIG"; then
        GATEWAY=$(sed -n 's/.*"address":"\([^"]*\)".*/\1/p' "$CONFIG" | head -n 1)
        gateway_address_ok "$GATEWAY" || { echo "the installed gateway address is unreadable; run again with --gateway and --gateway-ca" >&2; exit 2; }
        if [ ! -f "$GATEWAY_CA_DEST" ] || [ -L "$GATEWAY_CA_DEST" ]; then
            echo "the installed gateway has no CA at $GATEWAY_CA_DEST; run again with --gateway and --gateway-ca" >&2; exit 2
        fi
        GATEWAY_KEPT=yes
    fi
    [ -z "$GATEWAY" ] || GATEWAY_JSON=$(printf ',"gateway":{"address":"%s","ca_bundle":"%s"}' "$GATEWAY" "$GATEWAY_CA_DEST")
fi

for required in "$SCRIPT" "$RULES" "$SKILL"; do
    if [ ! -f "$required" ]; then
        echo "cannot find required source file: $required" >&2
        exit 1
    fi
done
if [ "$PROFILE" = level-2 ]; then
    for required in "$LEVEL2_SCRIPT" "$LEVEL2_SKILL"; do
        if [ ! -f "$required" ]; then
            echo "cannot find required Specialized Functions source file: $required" >&2
            exit 1
        fi
    done
fi

case "$(uname -s)" in
    Darwin)
        ROOT_GROUP=wheel
        IMMUTABLE="chflags schg"
        APPEND_ONLY="chflags sappnd"
        IMMUTABLE_OFF="chflags noschg"
        APPEND_ONLY_OFF="chflags nosappnd"
        hash_file() { shasum -a 256 "$1" | awk '{print $1}'; }
        hash_stdin() { shasum -a 256 | awk '{print $1}'; }
        stat_uid() { stat -f '%u' "$1"; }
        stat_owner() { stat -f '%Su' "$1"; }
        stat_perm() { stat -f '%Sp' "$1"; }
        ;;
    Linux)
        ROOT_GROUP=root
        IMMUTABLE="chattr +i"
        APPEND_ONLY="chattr +a"
        IMMUTABLE_OFF="chattr -i"
        APPEND_ONLY_OFF="chattr -a"
        hash_file() { sha256sum "$1" | awk '{print $1}'; }
        hash_stdin() { sha256sum | awk '{print $1}'; }
        stat_uid() { stat -c '%u' "$1"; }
        stat_owner() { stat -c '%U' "$1"; }
        stat_perm() { stat -c '%A' "$1"; }
        ;;
    *)
        echo "unsupported platform $(uname -s): macOS and Linux only" >&2
        exit 1
        ;;
esac

# The installed programs name /usr/bin/python3 absolutely, so PATH cannot choose the
# interpreter that reads the credential store. Refuse to install if it is not there.
PINNED_PYTHON=/usr/bin/python3
if [ ! -x "$PINNED_PYTHON" ]; then
    echo "error: $PINNED_PYTHON is missing. On macOS install the Command Line Tools" >&2
    echo "       (xcode-select --install), then run this again." >&2
    exit 1
fi
if [ "$(stat_uid "$PINNED_PYTHON")" != "0" ]; then
    echo "error: $PINNED_PYTHON is not owned by root; refusing to install" >&2
    exit 1
fi
# Run it, do not just stat it. On macOS /usr/bin/python3 is a root-owned stub that exists even
# with no Command Line Tools installed, so the two checks above pass and the real failure would
# surface later as an opaque xcrun error instead of the message below.
if ! "$PINNED_PYTHON" -c 'import sys' >/dev/null 2>&1; then
    echo "error: $PINNED_PYTHON exists but does not run. On macOS install the Command Line" >&2
    echo "       Tools (xcode-select --install), then run this again." >&2
    exit 1
fi

# Every ancestor of an installation path must be root-owned, not a symlink, and not
# writable by group or other -- otherwise the guard's own provenance check (which demands
# exactly this of its installed path) would fail closed after a successful install, with a
# confusing message. Checked before the plan is printed and before any change is made, so a
# reviewer sees the result under --plan too.
#
# A chown/chmod remedy is only offered for the destination directory itself: an ancestor
# above it (e.g. /usr/local on an Intel Homebrew Mac, owned by the console user) may be
# owned or managed by something else entirely, and "sudo chown" on it would be destructive
# advice, not a fix. For an ancestor, this refuses with an explanation instead of a remedy.
check_ancestor_ownership() {
    target=$1
    path=$1
    while :; do
        if [ -e "$path" ] || [ -L "$path" ]; then
            CHECKED=$((CHECKED + 1))
            if [ -L "$path" ]; then
                echo "refusing: $path is a symbolic link in the installation path" >&2
                echo "  remedy: replace it with a real, root-owned directory" >&2
                exit 1
            fi
            if [ "$(stat_uid "$path")" != 0 ]; then
                if [ "$path" = "$target" ]; then
                    echo "refusing: $path is not owned by root" >&2
                    echo "  remedy: sudo chown root:$ROOT_GROUP $path" >&2
                else
                    echo "refusing: $path is owned by $(stat_owner "$path"); the guard cannot be" >&2
                    echo "  installed under a prefix a non-root user can write. This may be the" >&2
                    echo "  Homebrew-on-Intel layout; installing the guard here needs a root-owned" >&2
                    echo "  prefix, which this installer does not provide." >&2
                fi
                exit 1
            fi
            case "$(stat_perm "$path")" in
                ?????w????|????????w?)
                    if [ "$path" = "$target" ]; then
                        echo "refusing: $path is writable by group or other" >&2
                        echo "  remedy: sudo chmod 755 $path" >&2
                    else
                        echo "refusing: $path is writable by group or other; the guard cannot be" >&2
                        echo "  installed under a prefix that is not exclusively root-writable, and" >&2
                        echo "  this installer does not change permissions above $target." >&2
                    fi
                    exit 1
                    ;;
            esac
            case "$(stat_perm "$path")" in
                ?????????[xt]) ;;
                *)
                    # A root-only directory here (a missing /usr/local/etc made under umask 077 by
                    # releases before 1.27.0's fix) hides the config from the guard, which runs as the user.
                    echo "refusing: $path cannot be entered by other users, so the guard, running" >&2
                    echo "  as you, could not reach its files" >&2
                    echo "  remedy: sudo chmod 755 $path" >&2
                    exit 1
                    ;;
            esac
        fi
        [ "$path" = / ] && break
        parent=$(dirname "$path")
        [ "$parent" = "$path" ] && break
        path=$parent
    done
}

SOURCE_SHA=$(hash_file "$SCRIPT")
RULES_SHA=$(hash_file "$RULES")
SKILL_SHA=$(hash_file "$SKILL")
LEVEL2_SCRIPT_SHA=
LEVEL2_SKILL_SHA=
if [ "$PROFILE" = level-2 ]; then
    LEVEL2_SCRIPT_SHA=$(hash_file "$LEVEL2_SCRIPT")
    LEVEL2_SKILL_SHA=$(hash_file "$LEVEL2_SKILL")
fi

USER_NAME=${SUDO_USER:-$(id -un)}
case "$(uname -s)" in
    Darwin) USER_DIR=$(id -P "$USER_NAME" | awk -F: '{print $9}') ;;
    Linux) USER_DIR=$(getent passwd "$USER_NAME" | awk -F: '{print $6}') ;;
esac
case "$USER_DIR" in
    /*) ;;
    *) echo "could not resolve an absolute home directory for $USER_NAME" >&2; exit 1 ;;
esac

LOG_DIR="$USER_DIR/.canvas-api-guard"
LOG="$LOG_DIR/audit.jsonl"
CODEX_DIR="$USER_DIR/.codex"
RULE_DEST="$CODEX_DIR/rules/canvas-api-guard.rules"
SKILL_DEST="$CODEX_DIR/skills/canvas-api-guard/SKILL.md"
LEVEL2_DEST="$DEST_DIR/canvas_api_operations.py"
LEVEL2_SKILL_DEST="$CODEX_DIR/skills/canvas-api-operations/SKILL.md"

root_owned_and_private() {              # what the guard's own provenance check demands
    [ "$(stat_uid "$1")" = 0 ] || return 1
    case "$(stat_perm "$1")" in ?????w????|????????w?) return 1 ;; esac
}

# Whether an installed file already matches the reviewed source: same, differs, missing, link,
# or perms. [same] compares SHA-256 and, for root-owned destinations, owner and mode too, so
# it means "installed correctly". A link is refused, not replaced, by the privileged step.
file_state() {
    if [ -L "$1" ]; then echo link
    elif [ ! -f "$1" ]; then echo missing
    elif [ "$(hash_file "$1")" != "$2" ]; then echo differs
    elif [ "$3" = root ] && ! root_owned_and_private "$1"; then echo perms
    else echo same
    fi
}

CONFIG_TEXT=$(printf '{"host":"%s","profile":"%s"%s}' "$CANVAS_HOST" "$PROFILE" "$GATEWAY_JSON")
CONFIG_SHA=$(printf '%s\n' "$CONFIG_TEXT" | hash_stdin)
DEST_STATE=$(file_state "$DEST" "$SOURCE_SHA" root)
CONFIG_STATE=$(file_state "$CONFIG" "$CONFIG_SHA" root)
RULES_STATE=$(file_state "$RULE_DEST" "$RULES_SHA" user)
SKILL_STATE=$(file_state "$SKILL_DEST" "$SKILL_SHA" user)
ROOT_STATES="$DEST_STATE $CONFIG_STATE"
GATEWAY_CA_STATE=kept
if [ -n "$GATEWAY_CA" ]; then
    GATEWAY_CA_STATE=$(file_state "$GATEWAY_CA_DEST" "$(hash_file "$GATEWAY_CA")" root)
    ROOT_STATES="$ROOT_STATES $GATEWAY_CA_STATE"
fi
USER_STATES="$RULES_STATE $SKILL_STATE"
if [ "$PROFILE" = level-2 ]; then
    LEVEL2_STATE=$(file_state "$LEVEL2_DEST" "$LEVEL2_SCRIPT_SHA" root)
    LEVEL2_SKILL_STATE=$(file_state "$LEVEL2_SKILL_DEST" "$LEVEL2_SKILL_SHA" user)
    ROOT_STATES="$ROOT_STATES $LEVEL2_STATE"
    USER_STATES="$USER_STATES $LEVEL2_SKILL_STATE"
fi
ROOT_CHANGES=no
for state in $ROOT_STATES; do [ "$state" = same ] || ROOT_CHANGES=yes; done
USER_CHANGES=no
for state in $USER_STATES; do [ "$state" = same ] || USER_CHANGES=yes; done

# The three top-level Codex settings the guard relies on. One awk pass over ~/.codex/config.toml
# reports each key's top-level value, whether it also appears inside a [table] (a profile's
# value overrides the top-level one), and whether the file has multi-line values (a
# triple-quoted string, or a line whose [ ] do not balance): such a file is never edited.
CODEX_CONFIG="$CODEX_DIR/config.toml"
CODEX_SETTINGS="sandbox_mode=workspace-write approval_policy=on-request approvals_reviewer=user"
SETTINGS_MARKER="# canvas-api-guard: Codex runs sandboxed and a person answers every prompt"
SECURITY_BIN=/usr/bin/security

# --uninstall. Everything install.sh put on this Mac for $USER_NAME, in reverse; the plan
# form lists it and changes nothing. Three deliberate keeps: the audit log and the review
# downloads (confidential education records, and the evidence the IT review relies on) stay
# unless --purge-data says otherwise; a Codex setting the person had before this installer
# stays - only the block under SETTINGS_MARKER, written by this installer, is removed, and
# only if that marker is still there verbatim; and the Keychain item is removed only when this
# runs as the person, because root cannot reach their login keychain - under sudo it prints
# the one command instead. The token itself is revoked in Canvas, never from here.
if [ "$UNINSTALL" = yes ]; then
    EUID_NOW=$(id -u)
    CONFIG_BACKUPS=$(ls "$CONFIG".bak-* 2>/dev/null || true)
    RULE_BACKUPS=$(ls "$RULE_DEST".bak-* 2>/dev/null || true)
    SKILL_DIR=$(dirname "$SKILL_DEST")
    LEVEL2_SKILL_DIR=$(dirname "$LEVEL2_SKILL_DEST")
    INSTALLED_COMMIT="$LOG_DIR/installed-commit"
    REVIEWS="$LOG_DIR/submission-reviews"
    present() { if [ -e "$1" ] || [ -L "$1" ]; then echo "[present]"; else echo "[absent]"; fi; }
    marker_present() { [ -f "$CODEX_CONFIG" ] && grep -qxF "$SETTINGS_MARKER" "$CODEX_CONFIG"; }
    ROOT_PRESENT=no
    for path in "$DEST" "$LEVEL2_DEST" "$CONFIG" "$GATEWAY_CA_DEST" "$CONFIG_DIR"; do
        [ -e "$path" ] || [ -L "$path" ] && ROOT_PRESENT=yes
    done
    USER_PRESENT=no
    for path in "$RULE_DEST" "$SKILL_DIR" "$LEVEL2_SKILL_DIR" "$INSTALLED_COMMIT"; do
        [ -e "$path" ] || [ -L "$path" ] && USER_PRESENT=yes
    done
    marker_present && USER_PRESENT=yes
    [ -n "$RULE_BACKUPS" ] && USER_PRESENT=yes
    if [ "$PURGE" = yes ]; then DATA_NOTE="deleted by --purge-data"; else DATA_NOTE="kept; --purge-data deletes it"; fi
    if marker_present; then SETTINGS_NOTE="[present] the block this installer added is removed"; else SETTINGS_NOTE="[absent] left alone: this installer's marker is not there"; fi
    # Where the token is revoked: the installed config knows the host; a fresh --host does too.
    REVOKE_HOST=$(sed -n 's/.*"host":"\([^"]*\)".*/\1/p' "$CONFIG" 2>/dev/null || true)
    REVOKE_HOST=${REVOKE_HOST:-$CANVAS_HOST}
    if [ -n "$REVOKE_HOST" ]; then REVOKE_AT="https://$REVOKE_HOST/profile/settings (Approved Integrations)"
    else REVOKE_AT="your Canvas site, under Account, Settings, Approved Integrations"; fi
    if [ "$PLAN" = yes ]; then
        cat <<EOP
canvas-api-guard uninstall plan (no changes made)
  executable:   $DEST $(present "$DEST")
  Specialized Functions executable: $LEVEL2_DEST $(present "$LEVEL2_DEST")
  config:       $CONFIG $(present "$CONFIG"), with its .bak-* copies and $CONFIG_DIR
  Codex rules:  $RULE_DEST $(present "$RULE_DEST"), with its .bak-* copies
  Codex skill:  $SKILL_DIR $(present "$SKILL_DIR")
  Specialized Functions skill: $LEVEL2_SKILL_DIR $(present "$LEVEL2_SKILL_DIR")
  Codex settings: $CODEX_CONFIG $SETTINGS_NOTE
  installed-commit: $INSTALLED_COMMIT $(present "$INSTALLED_COMMIT")
  audit log:    $LOG $(present "$LOG") $DATA_NOTE
  review downloads: $REVIEWS $(present "$REVIEWS") $DATA_NOTE
  Keychain:     item canvas-api-guard for $USER_NAME - removed when run as $USER_NAME, not under sudo
  Canvas token: stays valid until deleted at $REVOKE_AT
EOP
        if [ "$ROOT_PRESENT" = no ] && [ "$USER_PRESENT" = no ] && { [ "$PURGE" = no ] || [ ! -e "$LOG_DIR" ]; }; then
            echo; echo "Nothing to remove: canvas-api-guard is not installed for $USER_NAME (exit status 3)."
            exit 3
        fi
        echo
        if [ "$ROOT_PRESENT" = yes ]; then
            echo "Run the same command through sudo without --plan to remove all of this (exit status 0)."
            exit 0
        fi
        echo "Only files in $USER_NAME's home remain: rerun without --plan and without sudo (exit status 4)."
        exit 4
    fi
    if [ "$EUID_NOW" -ne 0 ] && [ "$ROOT_PRESENT" = yes ]; then
        echo "uninstall requires root while the program files are installed: rerun with sudo" >&2
        exit 1
    fi
    STAMP=$(date -u +%Y%m%dT%H%M%SZ)
    if [ "$EUID_NOW" -eq 0 ]; then
        [ -e "$DEST" ] && { $IMMUTABLE_OFF "$DEST" 2>/dev/null || true; }
        rm -f "$DEST" "$LEVEL2_DEST" "$CONFIG" "$GATEWAY_CA_DEST"
        for backup in $CONFIG_BACKUPS; do rm -f "$backup"; done
        [ -d "$CONFIG_DIR" ] && rmdir "$CONFIG_DIR" 2>/dev/null || true
        echo "removed the programs and $CONFIG_DIR"
    fi
    rm -f "$RULE_DEST"
    for backup in $RULE_BACKUPS; do rm -f "$backup"; done
    rm -rf "$SKILL_DIR" "$LEVEL2_SKILL_DIR"
    rm -f "$INSTALLED_COMMIT"
    echo "removed the Codex rules and skills"
    if marker_present; then
        cp -p "$CODEX_CONFIG" "$CODEX_CONFIG.bak-$STAMP"
        # The marker line and the settings lines this installer wrote right after it, and only
        # those: the run stops at the first line that is not one of the three known pairs.
        # ...plus the one blank line the installer put after the block; a trailing blank
        # from the appended-at-end case falls away with the command substitution.
        pruned=$(awk -v marker="$SETTINGS_MARKER" '
            BEGIN { inblock = 0; spacer = 0 }
            {
                if ($0 == marker) { inblock = 1; next }
                if (inblock) {
                    if ($0 == "sandbox_mode = \"workspace-write\"" || $0 == "approval_policy = \"on-request\"" || $0 == "approvals_reviewer = \"user\"") next
                    inblock = 0; spacer = 1
                }
                if (spacer) { spacer = 0; if ($0 == "") next }
                print
            }' "$CODEX_CONFIG")
        printf '%s\n' "$pruned" > "$CODEX_CONFIG"       # in place: keeps the file's owner and mode
        echo "removed this installer's settings block from $CODEX_CONFIG (backup beside it)"
    else
        echo "Codex settings in $CODEX_CONFIG left alone: this installer's marker is not there"
    fi
    if [ "$PURGE" = yes ]; then
        if [ -e "$LOG_DIR" ]; then
            [ -e "$LOG" ] && { $APPEND_ONLY_OFF "$LOG" 2>/dev/null || true; }
            rm -rf "$LOG_DIR"
            echo "deleted $LOG_DIR (audit log and review downloads)"
        fi
    elif [ -e "$LOG_DIR" ]; then
        echo "kept $LOG (audit log) and $REVIEWS: confidential records; rerun with --purge-data to delete them"
    fi
    if [ "$EUID_NOW" -eq 0 ]; then
        echo "Keychain: run as $USER_NAME, not under sudo, to remove the token item:"
        echo "  $SECURITY_BIN delete-generic-password -s canvas-api-guard -a $USER_NAME"
    elif "$SECURITY_BIN" delete-generic-password -s canvas-api-guard -a "$USER_NAME" >/dev/null 2>&1; then
        echo "removed the Canvas token item from $USER_NAME's Keychain"
    else
        echo "no Canvas token item in $USER_NAME's Keychain"
    fi
    echo "The token itself stays valid until you delete it in Canvas: $REVOKE_AT."
    echo "Quit and reopen the ChatGPT app so Codex drops the removed skills."
    exit 0
fi
CODEX_SCAN='/"""/ || /\047\047\047/ { print "complex" }
{
    bare = $0; gsub(/"[^"]*"/, "", bare); gsub(/\047[^\047]*\047/, "", bare); sub(/#.*/, "", bare)
    if (gsub(/\[/, "", bare) != gsub(/\]/, "", bare)) print "complex"
}
/^[ \t]*\[/ { table = 1; next }
/^[ \t]*(sandbox_mode|approval_policy|approvals_reviewer)[ \t]*=/ {
    key = $0; sub(/^[ \t]*/, "", key); sub(/[ \t]*=.*/, "", key)
    value = $0; sub(/^[^=]*=[ \t]*/, "", value); sub(/[ \t]*#.*/, "", value); sub(/[ \t]*$/, "", value)
    sub(/^["\047]/, "", value); sub(/["\047]$/, "", value)
    print (table ? "table:" : "top:") key "=" value
}
'
SCAN=
if [ -f "$CODEX_CONFIG" ]; then
    SCAN=$(tr -d '\r' < "$CODEX_CONFIG" | awk "$CODEX_SCAN")
fi
scan_has() { printf '%s\n' "$SCAN" | grep -q "^$1"; }          # one token per line
SETTINGS_MISSING=
SETTINGS_KEPT=
SETTINGS_TABLE=
SETTINGS_ADD="$SETTINGS_MARKER"
for pair in $CODEX_SETTINGS; do
    key=${pair%%=*}
    if scan_has "table:$key="; then SETTINGS_TABLE="$SETTINGS_TABLE $key"; fi
    if scan_has "top:$key="; then
        have=$(printf '%s\n' "$SCAN" | sed -n "s/^top:$key=//p" | tail -1)
        [ "$have" = "${pair#*=}" ] || SETTINGS_KEPT="$SETTINGS_KEPT $key=$have"
    else                                            # \n is expanded by awk -v, not the shell
        SETTINGS_MISSING="$SETTINGS_MISSING $key"
        SETTINGS_ADD="$SETTINGS_ADD\\n$key = \"${pair#*=}\""
    fi
done
if scan_has 'complex$'; then SETTINGS_PLAIN=no; else SETTINGS_PLAIN=yes; fi
SETTINGS_ATTENTION=no
if [ -z "$SETTINGS_MISSING" ]; then
    SETTINGS_STATE="settings same"
elif [ "$SETTINGS_PLAIN" = no ]; then
    SETTINGS_STATE="settings missing:$SETTINGS_MISSING; not edited: multi-line values"; SETTINGS_ATTENTION=yes
elif [ -L "$CODEX_CONFIG" ]; then
    SETTINGS_STATE="settings link; missing:$SETTINGS_MISSING"; USER_CHANGES=yes
else
    SETTINGS_STATE="settings missing:$SETTINGS_MISSING"; USER_CHANGES=yes
fi
[ -z "$SETTINGS_KEPT$SETTINGS_TABLE" ] || SETTINGS_ATTENTION=yes
settings_warning() {
    [ "$SETTINGS_ATTENTION" = yes ] || return 0
    echo
    echo "WARNING: $CODEX_CONFIG needs a person. The guard's review model needs the values in"
    echo "codex/config.toml, above all approvals_reviewer = \"user\", so that a person, not a"
    echo "reviewer model, answers every Canvas write prompt."
    [ -z "$SETTINGS_KEPT" ] || echo "  set differently and left alone:$SETTINGS_KEPT"
    [ -z "$SETTINGS_TABLE" ] || echo "  also set inside a [table], whose value overrides the top level:$SETTINGS_TABLE"
    [ "$SETTINGS_PLAIN" = yes ] || [ -z "$SETTINGS_MISSING" ] \
        || echo "  not edited because the file has multi-line values; add at the top yourself:$SETTINGS_MISSING"
}

SOURCE_STATE="release archive or non-git source"
if command -v git >/dev/null 2>&1 && git -C "$SRC_DIR" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    REVISION=$(git -C "$SRC_DIR" rev-parse HEAD)
    if [ -n "$(git -C "$SRC_DIR" status --porcelain --untracked-files=no)" ]; then
        SOURCE_STATE="git revision $REVISION with tracked modifications"
        if [ "$PLAN" = no ] && [ "$ALLOW_DIRTY" = no ]; then
            echo "refusing to install a modified checkout: $SOURCE_STATE" >&2
            echo "commit/revert the changes, or rerun with --allow-dirty after reviewing the hash" >&2
            exit 1
        fi
    else
        SOURCE_STATE="clean git revision $REVISION"
    fi
fi

CHECKED=0
check_ancestor_ownership "$DEST_DIR"
check_ancestor_ownership "$CONFIG_DIR"

if [ "$PLAN" = yes ]; then
    cat <<EOP
canvas-api-guard installation plan (no changes made)
  source:       $SOURCE_STATE
  guard sha:    $SOURCE_SHA
  rules sha:    $RULES_SHA
  skill sha:    $SKILL_SHA
  ancestor check: $CHECKED components checked; existing ancestors of $DEST_DIR and
                  $CONFIG_DIR are root-owned, not links, not group/other-writable;
                  missing components will be created root-owned
  Canvas host:  $CANVAS_HOST
  executable:   $DEST (root:$ROOT_GROUP, 0555) [$DEST_STATE]
  config:       $CONFIG (root:$ROOT_GROUP, 0644; profile $PROFILE_LABEL; compatibility key $PROFILE) [$CONFIG_STATE]
EOP
    if [ -n "$GATEWAY" ]; then
        cat <<EOP
  gateway:      $GATEWAY (no token is stored here; the gateway adds it)
  gateway CA: $GATEWAY_CA_DEST (root:$ROOT_GROUP, 0644) [$GATEWAY_CA_STATE]
EOP
    fi
    cat <<EOP
  audit log:    $LOG ($USER_NAME, 0600; containing confidential education records; kept)
  Codex rules:  $RULE_DEST ($USER_NAME, 0644) [$RULES_STATE]
  Codex skill:  $SKILL_DEST ($USER_NAME, 0644) [$SKILL_STATE]
  Codex config: $CODEX_CONFIG ($USER_NAME; three top-level settings) [$SETTINGS_STATE]
EOP
    settings_warning
    if [ "$PROFILE" = level-2 ]; then
        cat <<EOP
  Specialized Functions executable: $LEVEL2_DEST (root:$ROOT_GROUP, 0555) [$LEVEL2_STATE]
  Specialized Functions skill:      $LEVEL2_SKILL_DEST ($USER_NAME, 0644) [$LEVEL2_SKILL_STATE]
  Specialized Functions sha:        $LEVEL2_SCRIPT_SHA
  Specialized Functions skill sha:  $LEVEL2_SKILL_SHA
EOP
    fi
    if [ "$ROOT_CHANGES" = no ] && [ "$USER_CHANGES" = no ]; then
        echo
        if [ "$SETTINGS_ATTENTION" = yes ]; then
            echo "Installed files are current; the Codex settings above need a person (exit status 5)."
            exit 5
        fi
        echo "Nothing to do: every installed file already matches this source (exit status 3)."
        exit 3
    fi
    cat <<EOP

[state] compares the installed file's SHA-256 with the reviewed source, plus owner and mode for
root-owned files. A sudo run rewrites the root-owned files and backs up any that differed; a
[link] is refused, not replaced.
The installer performs no Canvas request and does not read or store a token.
EOP
    if [ "$ROOT_CHANGES" = no ]; then
        echo "Only the Codex rules, skills, or settings in $USER_NAME's home differ: rerun the same"
        echo "command without --plan and without sudo (exit status 4)."
        exit 4
    fi
    echo "Run the same command through sudo without --plan only after reviewing this plan."
    exit 0
fi

# Without root, only the user-owned Codex files may be replaced, and only when every
# root-owned file is already installed correctly.
if [ "$(id -u)" -ne 0 ] && [ "$ROOT_CHANGES" = yes ]; then
    echo "installation requires root ownership: rerun with sudo after reviewing --plan" >&2
    exit 1
fi

STAMP=$(date -u +%Y%m%dT%H%M%SZ)
SETTINGS_ADDED=
backup_if_different() {
    source_file=$1
    destination_file=$2
    if [ -f "$destination_file" ] && ! cmp -s "$source_file" "$destination_file"; then
        cp -p "$destination_file" "$destination_file.bak-$STAMP"
        echo "backed up $destination_file"
    fi
}

refuse_link() {
    if [ -L "$1" ]; then
        echo "refusing to replace a symbolic link: $1" >&2
        exit 1
    fi
}

ensure_user_dir() {
    if [ -L "$1" ]; then
        echo "refusing a symbolic-link installation directory: $1" >&2
        exit 1
    fi
    if [ -e "$1" ] && [ ! -d "$1" ]; then
        echo "installation directory path is not a directory: $1" >&2
        exit 1
    fi
    if [ ! -d "$1" ]; then
        install -d -o "$USER_NAME" -m 0700 "$1"
    fi
}

for destination in "$DEST" "$CONFIG" "$GATEWAY_CA_DEST" "$LOG" "$RULE_DEST" "$SKILL_DEST"; do
    refuse_link "$destination"
done
if [ -n "$SETTINGS_MISSING" ] && [ "$SETTINGS_PLAIN" = yes ]; then
    refuse_link "$CODEX_CONFIG"                  # only when it is about to be edited
fi
if [ "$PROFILE" = level-2 ]; then
    refuse_link "$LEVEL2_DEST"
    refuse_link "$LEVEL2_SKILL_DEST"
fi

if [ "$(id -u)" -eq 0 ]; then
    # A missing parent (/usr/local/etc on a Mac without Homebrew) takes the umask, and the
    # launcher's 077 would leave it root-only: the guard, run as the user, could not read its config.
    (umask 022; install -d -o root -g "$ROOT_GROUP" -m 0755 "$DEST_DIR" "$CONFIG_DIR")
    backup_if_different "$SCRIPT" "$DEST"
    install -o root -g "$ROOT_GROUP" -m 0555 "$SCRIPT" "$DEST"
    if [ -n "$GATEWAY_CA" ]; then
        install -o root -g "$ROOT_GROUP" -m 0644 "$GATEWAY_CA" "$GATEWAY_CA_DEST"
    fi
    CONFIG_TEMP="$CONFIG_DIR/config.json.tmp.$$"
    printf '%s\n' "$CONFIG_TEXT" > "$CONFIG_TEMP"
    chown root:"$ROOT_GROUP" "$CONFIG_TEMP"
    chmod 0644 "$CONFIG_TEMP"
    if [ -f "$CONFIG" ] && ! cmp -s "$CONFIG_TEMP" "$CONFIG"; then
        cp -p "$CONFIG" "$CONFIG.bak-$STAMP"
        echo "backed up $CONFIG"
    fi
    mv -f "$CONFIG_TEMP" "$CONFIG"
    if [ "$PROFILE" = level-2 ]; then
        backup_if_different "$LEVEL2_SCRIPT" "$LEVEL2_DEST"
        install -o root -g "$ROOT_GROUP" -m 0555 "$LEVEL2_SCRIPT" "$LEVEL2_DEST"
    fi
fi

ensure_user_dir "$LOG_DIR"
chown "$USER_NAME" "$LOG_DIR"
chmod 0700 "$LOG_DIR"
if [ ! -f "$LOG" ]; then
    install -o "$USER_NAME" -m 0600 /dev/null "$LOG"
fi
chown "$USER_NAME" "$LOG"
chmod 0600 "$LOG"

ensure_user_dir "$CODEX_DIR"
ensure_user_dir "$CODEX_DIR/rules"
ensure_user_dir "$CODEX_DIR/skills"
ensure_user_dir "$CODEX_DIR/skills/canvas-api-guard"
backup_if_different "$RULES" "$RULE_DEST"
backup_if_different "$SKILL" "$SKILL_DEST"
install -o "$USER_NAME" -m 0644 "$RULES" "$RULE_DEST"
install -o "$USER_NAME" -m 0644 "$SKILL" "$SKILL_DEST"
if [ "$PROFILE" = level-2 ]; then
    ensure_user_dir "$CODEX_DIR/skills/canvas-api-operations"
    backup_if_different "$LEVEL2_SKILL" "$LEVEL2_SKILL_DEST"
    install -o "$USER_NAME" -m 0644 "$LEVEL2_SKILL" "$LEVEL2_SKILL_DEST"
fi
if [ -n "$SETTINGS_MISSING" ] && [ "$SETTINGS_PLAIN" = yes ]; then
    if [ -f "$CODEX_CONFIG" ]; then
        cp -p "$CODEX_CONFIG" "$CODEX_CONFIG.bak-$STAMP"
        echo "backed up $CODEX_CONFIG"
    else
        install -o "$USER_NAME" -m 0600 /dev/null "$CODEX_CONFIG"
    fi
    merged=$(awk -v add="$SETTINGS_ADD" 'BEGIN { done = 0 }
        /^[[:space:]]*\[/ && !done { print add; print ""; done = 1 }
        { print }
        END { if (!done) { print ""; print add } }' "$CODEX_CONFIG")
    printf '%s\n' "$merged" > "$CODEX_CONFIG"       # in place: keeps the file's owner and mode
    SETTINGS_ADDED=$SETTINGS_MISSING
fi

INSTALLED_SHA=$(hash_file "$DEST")
INSTALLED_RULES_SHA=$(hash_file "$RULE_DEST")
INSTALLED_SKILL_SHA=$(hash_file "$SKILL_DEST")
if [ "$INSTALLED_SHA" != "$SOURCE_SHA" ]; then
    echo "installed executable hash does not match the reviewed source" >&2
    exit 1
fi
if [ "$INSTALLED_RULES_SHA" != "$RULES_SHA" ]; then
    echo "installed rules hash does not match the reviewed source" >&2
    exit 1
fi
if [ "$INSTALLED_SKILL_SHA" != "$SKILL_SHA" ]; then
    echo "installed skill hash does not match the reviewed source" >&2
    exit 1
fi
if [ "$PROFILE" = level-2 ]; then
    if [ "$(hash_file "$LEVEL2_DEST")" != "$LEVEL2_SCRIPT_SHA" ]; then
        echo "installed Specialized Functions executable hash does not match the reviewed source" >&2
        exit 1
    fi
    if [ "$(hash_file "$LEVEL2_SKILL_DEST")" != "$LEVEL2_SKILL_SHA" ]; then
        echo "installed Specialized Functions skill hash does not match the reviewed source" >&2
        exit 1
    fi
fi

cat <<EON
installed canvas-api-guard
  source:       $SOURCE_STATE
  guard sha:    $INSTALLED_SHA
  rules sha:    $INSTALLED_RULES_SHA
  skill sha:    $INSTALLED_SKILL_SHA
  executable:   $DEST
  config:       $CONFIG
  audit log:    $LOG
  Codex rules:  $RULE_DEST
  Codex skill:  $SKILL_DEST
  Codex config: $CODEX_CONFIG (added:${SETTINGS_ADDED:- nothing})
EON
settings_warning
if [ "$PROFILE" = level-2 ]; then
    cat <<EON
  Specialized Functions executable: $LEVEL2_DEST
  Specialized Functions skill:      $LEVEL2_SKILL_DEST
EON
fi
cat <<EON

No Canvas request was made and no token was read or stored.
EON
if [ -n "$GATEWAY" ]; then
    echo "Gateway mode: no token is stored here; the credential gateway at $GATEWAY adds it."
else
    cat <<EON
Next, as $USER_NAME, use a visible terminal to run:
  $DEST --set-token
EON
fi
cat <<EON

Optional hardening (not run automatically; each needs an administrative change to undo):
  sudo $IMMUTABLE $DEST
  sudo $APPEND_ONLY $LOG
EON
