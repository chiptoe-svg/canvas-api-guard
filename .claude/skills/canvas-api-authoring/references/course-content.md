# Course content

Announcements, pages, modules and the module items inside them, the course home page,
which navigation tabs a student actually sees, and copying a course into a new term. An announcement and a page each turn out to be
two settings that must agree, not one; both traps are called out explicitly below.

### Posting an announcement

**What Canvas does.** An announcement is not a separate Canvas object. `announcements.html`
says so directly: "This API is Announcement-specific. See also the Discussion Topics API, which
operates on Announcements also," and every example response on that page is a `DiscussionTopic`.
The page documents exactly one endpoint, a read-only `GET` that lists announcements across one
or more courses at once. An announcement is created the same way any discussion topic is
created — on `discussion_topics.html`'s create endpoint — by setting `is_announcement` to true,
which "requires announcment-posting permissions" and moves the topic "into the announcement's
section rather than the discussions section." The same course's announcements can also be
listed from inside the discussion topics list endpoint with `only_announcements=true`, a second,
course-scoped way to the same objects.

**Endpoints.**

| Verb | Path | Purpose |
| --- | --- | --- |
| POST | `/api/v1/courses/:course_id/discussion_topics` | Create a discussion topic, or an announcement when `is_announcement=true` |
| PUT | `/api/v1/courses/:course_id/discussion_topics/:topic_id` | Update a topic, including toggling `is_announcement` |
| GET | `/api/v1/courses/:course_id/discussion_topics` | List topics in a course; `only_announcements=true` returns announcements only |
| GET | `/api/v1/announcements` | List announcements across one or more courses (read-only) |

**Parameters.**
- `title`, `message` — string, discussion topic create/update.
- `is_announcement` — boolean, discussion topic create/update; "If true, this topic is an
  announcement."
- `published` — boolean, discussion topic create/update.
- `specific_sections` — string, discussion topic create/update.
- `lock_comment` — boolean, discussion topic create/update.
- `podcast_enabled`, `podcast_has_student_posts` — boolean, discussion topic create/update.
- `only_announcements` — boolean, discussion topic list-only.
- `context_codes[]` — string, `Required`, announcements list-only.
- `include` — array, announcements list-only. Allowed values: `sections`,
  `sections_user_count`.

**Traps.**
- `announcements.html` documents exactly one endpoint, a `GET`, and no create, update, or
  delete verb anywhere on the page. A caller looking on this page for the announcement create
  call will not find one; creation happens on `discussion_topics.html`'s create endpoint with
  `is_announcement=true` (docs: https://canvas.instructure.com/doc/api/announcements.html; docs:
  https://canvas.instructure.com/doc/api/discussion_topics.html).
- `specific_sections` "Can only be present only on announcements and only those that are for a
  course (as opposed to a group)" — section-scoping only works for course announcements, not
  group ones, and only when `is_announcement` is true, not on an ordinary discussion topic
  (docs: https://canvas.instructure.com/doc/api/discussion_topics.html).
- `lock_comment` only has a documented effect "If is_announcement and lock_comment are true" —
  sending it on an ordinary discussion topic has no stated effect (docs:
  https://canvas.instructure.com/doc/api/discussion_topics.html).
- `context_codes[]` on the announcements list "Only courses are presently supported" even
  though the parameter name is generic — group announcements cannot be listed through this
  endpoint (docs: https://canvas.instructure.com/doc/api/announcements.html).

**Source.** https://canvas.instructure.com/doc/api/announcements.html, fetched 2026-09-10; https://canvas.instructure.com/doc/api/discussion_topics.html, fetched 2026-09-10

### Delaying an announcement until a date

**What Canvas does.** Both create and update on `discussion_topics.html` carry
`delayed_post_at`: "If a timestamp is given, the topic will not be published until that time."
That is the field that delays an announcement's first appearance, and it is the same field
ordinary discussion topics use — nothing about its name is announcement-specific. A second,
separate field, `lock_at`, "will be scheduled to lock" the topic for comments; it governs when
discussion closes, not when the announcement first appears. `announcements.html`'s own list
endpoint reflects delayed posting from the reader's side: `start_date`/`end_date` filter by
`posted_at`, and "Announcements scheduled for future posting will only be returned to course
administrators" — a student querying the same window will not see them yet.

**Endpoints.**

| Verb | Path | Purpose |
| --- | --- | --- |
| POST | `/api/v1/courses/:course_id/discussion_topics` | Create a topic or announcement with a future `delayed_post_at` |
| PUT | `/api/v1/courses/:course_id/discussion_topics/:topic_id` | Change `delayed_post_at` or `lock_at` on an existing one |
| GET | `/api/v1/announcements` | List announcements, filtered by `start_date`/`end_date`/`available_after` |

**Parameters.**
- `delayed_post_at` — DateTime, discussion topic create/update; "the topic will not be published
  until that time."
- `lock_at` — DateTime, discussion topic create/update; "the topic will be scheduled to lock."
- `start_date`, `end_date` — Date, announcements list-only.
- `available_after` — Date, announcements list-only; "Effective only for students (who don't
  have moderate forum right)."

**Traps.**
- `delayed_post_at` delays when a topic is *posted*; `lock_at` is a separate field that governs
  when it locks for comments. Nothing on the page says setting one affects the other, and a
  topic can carry both at once, pointed at different dates (docs:
  https://canvas.instructure.com/doc/api/discussion_topics.html).
- `available_after` is "Effective only for students (who don't have moderate forum right)" — an
  instructor's own read of the same announcement is not filtered by it the same way (docs:
  https://canvas.instructure.com/doc/api/announcements.html).
- `start_date` "Defaults to 14 days ago" and `end_date` "Defaults to 28 days from start_date" —
  a caller who omits both expecting "every announcement" instead gets a roughly six-week window
  (docs: https://canvas.instructure.com/doc/api/announcements.html).

**Source.** https://canvas.instructure.com/doc/api/discussion_topics.html, fetched 2026-09-10; https://canvas.instructure.com/doc/api/announcements.html, fetched 2026-09-10

### Creating a page

**What Canvas does.** A page is created inside a course (or group) with a required `title`;
everything else is optional. Pages are identified in later calls by either a numeric id or a
URL slug, and the documentation warns these can collide: "if you have a page whose ID is 7 and
another whose ID is 8 and whose URL is '7', the endpoint `/api/v1/courses/:course_id/pages/7`
will refer to the latter (ID 8)" — the URL wins the ambiguity, and `page_id:7` is the documented
way to force an id lookup.

**Endpoints.**

| Verb | Path | Purpose |
| --- | --- | --- |
| POST | `/api/v1/courses/:course_id/pages` | Create a new wiki page |
| GET | `/api/v1/courses/:course_id/pages` | List pages in a course |
| GET | `/api/v1/courses/:course_id/pages/:url_or_id` | Retrieve a wiki page |

**Parameters.**
- `wiki_page[title]` — string, `Required` on create.
- `wiki_page[body]` — string.
- `wiki_page[editing_roles]` — string. Allowed values: `teachers`, `students`, `members`,
  `public`.
- `wiki_page[notify_of_update]` — boolean.
- `wiki_page[published]` — boolean.
- `wiki_page[front_page]` — boolean, create/update; "Set an unhidden page as the front page (if
  true)."
- `wiki_page[publish_at]` — DateTime, create/update.
- `sort`, `order`, `search_term`, `published` — list-only.

**Traps.**
- The page-identifier ambiguity example is literal: a request for `/pages/7` can resolve to a
  page whose id is 8, because "the URL takes precedence" over the id whenever both exist. Code
  that assumes a numeric path segment always means the numeric id will fetch the wrong page
  (docs: https://canvas.instructure.com/doc/api/pages.html).
- `wiki_page[front_page]`'s entire documented condition is "Set an unhidden page as the front
  page (if true)" — the page never defines what "unhidden" means for this purpose or what
  happens when it is sent for a hidden one (docs:
  https://canvas.instructure.com/doc/api/pages.html).

**Source.** https://canvas.instructure.com/doc/api/pages.html, fetched 2026-09-10

### Editing a page, and its url versus its title

**What Canvas does.** Editing a page's `title` or `body` uses the same update endpoint whether
the caller identifies the page by id or by url. The documentation is explicit about one
consequence: "changing a page's title will change its url. The updated url will be returned in
the result." Past versions of a page are read back through a separate revisions endpoint, and
restored with a dedicated revert call rather than by editing history directly.

**Endpoints.**

| Verb | Path | Purpose |
| --- | --- | --- |
| PUT | `/api/v1/courses/:course_id/pages/:url_or_id` | Update the title or contents of a wiki page |
| GET | `/api/v1/courses/:course_id/pages/:url_or_id/revisions` | List revisions |
| GET | `/api/v1/courses/:course_id/pages/:url_or_id/revisions/latest` | Show the latest revision |
| GET | `/api/v1/courses/:course_id/pages/:url_or_id/revisions/:revision_id` | Show one revision |
| POST | `/api/v1/courses/:course_id/pages/:url_or_id/revisions/:revision_id` | Revert to a prior revision |

**Parameters.**
- `wiki_page[title]` — string, update; "changing a page's title will change its url."
- `wiki_page[body]` — string, update.
- `revision_id` — path segment identifying a specific `PageRevision`.
- `summary` — boolean, revision show-only; "the following fields are not included in the index
  action and may be omitted from the show action via summary=1."

**Traps.**
- Changing `wiki_page[title]` changes the page's url as a documented side effect. A caller that
  has cached a page's url for later lookups must re-read the response after any title edit, or
  its next request by the old url will not resolve (docs:
  https://canvas.instructure.com/doc/api/pages.html).
- "You cannot specify the ID when creating a page. If you pass a numeric value as the page
  identifier and that does not represent a page ID that already exists, it will be interpreted
  as a URL" — this note sits under Update/create page, meaning a `PUT` to a numeric-looking
  `url_or_id` that doesn't match an existing id creates a new page whose literal url is that
  numeral, not a page with that id (docs: https://canvas.instructure.com/doc/api/pages.html).
- Nothing on the page documents editing or deleting one specific historic revision directly —
  the only documented way back to an old body is the revert endpoint, which itself returns a
  fresh `Page` object rather than the `PageRevision` it reverted to (docs:
  https://canvas.instructure.com/doc/api/pages.html).

**Source.** https://canvas.instructure.com/doc/api/pages.html, fetched 2026-09-10

### Publishing a page

**What Canvas does.** `wiki_page[published]` is a plain boolean on the same create/update
endpoint as everything else about a page. `wiki_page[publish_at]` layers a scheduled variant on
top of it, but the two endpoints describe the interaction differently: create's description says
"If a future date is supplied, the page will be unpublished and `wiki_page[published]` will be
ignored," while update's says "If a future date is set and the page is already published, it
will be unpublished" — update's wording is conditioned on the page's current state in a way
create's is not.

**Endpoints.**

| Verb | Path | Purpose |
| --- | --- | --- |
| POST | `/api/v1/courses/:course_id/pages` | Create a page, optionally scheduled |
| PUT | `/api/v1/courses/:course_id/pages/:url_or_id` | Publish, unpublish, or reschedule a page |

**Parameters.**
- `wiki_page[published]` — boolean, create/update; "whether the page is published (true) or
  draft state (false)."
- `wiki_page[publish_at]` — DateTime, create/update; "This will have no effect unless the
  'Scheduled Page Publication' feature is enabled in the account."
- `hide_from_students` — boolean, response field only; "(DEPRECATED) whether this page is
  hidden from students (note: this is always reflected as the inverse of the published value)."

**Traps.**
- `wiki_page[publish_at]` "will have no effect unless the 'Scheduled Page Publication' feature
  is enabled in the account" — setting it on an account without that feature does nothing,
  silently, with no documented error (docs: https://canvas.instructure.com/doc/api/pages.html).
- Create's and update's prose for `wiki_page[publish_at]` describe its interaction with
  publishing in different terms — create says a future date makes `wiki_page[published]` itself
  be ignored; update says a future date unpublishes a page that "is already published." Neither
  endpoint states what happens on update if `publish_at` is set to a future date on a page that
  is *not* already published (docs: https://canvas.instructure.com/doc/api/pages.html).
- `hide_from_students` is documented "always... the inverse of the published value" and has no
  request parameter of its own — only `wiki_page[published]` can be set; sending
  `hide_from_students` directly is not documented to do anything (docs:
  https://canvas.instructure.com/doc/api/pages.html).

**Source.** https://canvas.instructure.com/doc/api/pages.html, fetched 2026-09-10

### Making a page the course home page

**What Canvas does.** Two separate settings decide what a student lands on when they open a
course, and the two fetched pages never cross-reference each other. `wiki_page[front_page]`
(the page create/update endpoint, `pages.html`) designates which single page is the wiki's front
page: "Set an unhidden page as the front page (if true)." `course[default_view]` (the course
create/update endpoint, `courses.html`) is what actually decides which kind of screen a course
shows first at all; its literal, verbatim allowed values are `feed`, `wiki`, `modules`,
`syllabus`, `assignments`, described respectively as "Recent Activity Dashboard," "Wiki Front
Page," "Course Modules/Sections Page," "Course Syllabus Page," and "Course Assignments List." A
front page only appears as the course home page when `default_view` is set to `wiki`; setting
either one without the other gets a course whose home page is not what the caller intended.

**Endpoints.**

| Verb | Path | Purpose |
| --- | --- | --- |
| GET | `/api/v1/courses/:course_id/front_page` | Retrieve the content of the current front page |
| PUT | `/api/v1/courses/:course_id/front_page` | Update the *content* of the current front page |
| POST | `/api/v1/courses/:course_id/pages` | Create a page and, optionally, mark it the front page |
| PUT | `/api/v1/courses/:course_id/pages/:url_or_id` | Mark an existing page the front page |
| POST | `/api/v1/accounts/:account_id/courses` | Create a course, with a `default_view` |
| PUT | `/api/v1/courses/:id` | Change a course's `default_view` |

**Parameters.**
- `wiki_page[front_page]` — boolean, page create/update; "Set an unhidden page as the front page
  (if true)."
- `course[default_view]` — string, course create/update. Allowed values: `feed`, `wiki`,
  `modules`, `syllabus`, `assignments`.

**Traps.**
- The dedicated `PUT /api/v1/courses/:course_id/front_page` endpoint's own parameter table has
  no `wiki_page[front_page]` field at all — it only carries `wiki_page[title]`,
  `wiki_page[body]`, `wiki_page[editing_roles]`, `wiki_page[notify_of_update]`, and
  `wiki_page[published]`. It edits whichever page is *already* the front page; designating a
  *different* page as front page happens on the ordinary page create or update endpoint's own
  `wiki_page[front_page]` parameter, not here (docs:
  https://canvas.instructure.com/doc/api/pages.html).
- The create-course endpoint's own descriptive bullets for `course[default_view]` list only
  `'feed'`, `'modules'`, `'assignments'`, `'syllabus'` — `wiki` is missing from that prose —
  while the same field's Allowed-values list on that same endpoint does include `wiki`. The
  update-course endpoint's prose bullets, by contrast, list all five including `'wiki' Wiki
  Front Page` (docs: https://canvas.instructure.com/doc/api/courses.html).
- Neither `pages.html` nor `courses.html` documents what happens if only one of the two settings
  is made: `wiki_page[front_page]=true` with `default_view` left as something other than `wiki`
  leaves the marked page unseen as a home page, and `default_view=wiki` with no page carrying
  `front_page=true` is not addressed by either page at all (docs:
  https://canvas.instructure.com/doc/api/pages.html; docs:
  https://canvas.instructure.com/doc/api/courses.html).

**Source.** https://canvas.instructure.com/doc/api/pages.html, fetched 2026-09-10; https://canvas.instructure.com/doc/api/courses.html, fetched 2026-09-10

### Building a module

**What Canvas does.** A module is a named, positioned container inside a course, created with
one required field, `module[name]`. `module[prerequisite_module_ids][]` chains modules together
and `module[unlock_at]` gates one by date; `module[require_sequential_progress]` and
`module[publish_final_grade]` are plain booleans on the same object. If any active
`AssignmentOverride` exists on a module, "then only students who have an applicable override can
access the module and are assigned its items" — a module can itself be scoped the same way an
assignment is.

**Endpoints.**

| Verb | Path | Purpose |
| --- | --- | --- |
| GET | `/api/v1/courses/:course_id/modules` | List modules in a course |
| GET | `/api/v1/courses/:course_id/modules/:id` | Show one module |
| POST | `/api/v1/courses/:course_id/modules` | Create a module |
| PUT | `/api/v1/courses/:course_id/modules/:id` | Update a module |
| DELETE | `/api/v1/courses/:course_id/modules/:id` | Delete a module |
| PUT | `/api/v1/courses/:course_id/modules/:id/relock` | Reset and recalculate module progressions |

**Parameters.**
- `module[name]` — string, `Required` on create.
- `module[unlock_at]` — DateTime.
- `module[position]` — integer.
- `module[require_sequential_progress]` — boolean.
- `module[prerequisite_module_ids][]` — string (array); "Prerequisite modules must precede this
  module (i.e. have a lower position value), otherwise they will be ignored."
- `module[publish_final_grade]` — boolean.
- `module[published]` — boolean, update-only.

**Traps.**
- `module[prerequisite_module_ids][]` documents its own failure mode: a module whose position is
  not lower than the module being created "will be ignored" as a prerequisite, silently, with no
  error (docs: https://canvas.instructure.com/doc/api/modules.html).
- `module[published]` appears only in the Update module endpoint's parameter table, not
  Create's — there is no documented way to publish a module in the same call that creates it
  (docs: https://canvas.instructure.com/doc/api/modules.html).
- The relock endpoint exists precisely because publishing is not retroactive: "Adding
  progression requirements to an active course will not lock students out of modules they have
  already unlocked unless this action is called" (docs:
  https://canvas.instructure.com/doc/api/modules.html).

**Source.** https://canvas.instructure.com/doc/api/modules.html, fetched 2026-09-10

### Putting things in a module

**What Canvas does.** A module item wraps a reference to some other piece of content —
`module_item[type]` names which kind, and its literal, verbatim allowed values are `File`,
`Page`, `Discussion`, `Assignment`, `Quiz`, `SubHeader`, `ExternalUrl`, `ExternalTool`.
`module_item[content_id]` points at the underlying object and is "Required, except for
'ExternalUrl', 'Page', and 'SubHeader' types" — the inverse case, `module_item[page_url]`, is
"Required for 'Page' type" instead of a content id. `module_item[indent]` is a "0-based indent
level" used only to show hierarchy in the module's display; it does not itself nest one item's
completion inside another's.

**Endpoints.**

| Verb | Path | Purpose |
| --- | --- | --- |
| GET | `/api/v1/courses/:course_id/modules/:module_id/items` | List items in a module |
| GET | `/api/v1/courses/:course_id/modules/:module_id/items/:id` | Show one module item |
| POST | `/api/v1/courses/:course_id/modules/:module_id/items` | Create a module item |
| PUT | `/api/v1/courses/:course_id/modules/:module_id/items/:id` | Update a module item |
| DELETE | `/api/v1/courses/:course_id/modules/:module_id/items/:id` | Delete a module item |

**Parameters.**
- `module_item[title]` — string.
- `module_item[type]` — string, `Required` on create. Allowed values: `File`, `Page`,
  `Discussion`, `Assignment`, `Quiz`, `SubHeader`, `ExternalUrl`, `ExternalTool`.
- `module_item[content_id]` — string, `Required` on create except for `ExternalUrl`, `Page`, and
  `SubHeader` types.
- `module_item[position]` — integer.
- `module_item[indent]` — integer; "0-based indent level."
- `module_item[page_url]` — string, create-only; "Required for 'Page' type."
- `module_item[external_url]` — string; "Required for 'ExternalUrl' and 'ExternalTool' types."
- `module_item[new_tab]` — boolean; "Only applies to 'ExternalTool' type."
- `module_item[iframe][width]`, `module_item[iframe][height]` — integer, create-only.
- `module_item[module_id]` — string, update-only; "Move this item to another module... The
  target module must be in the same course."

**Traps.**
- `module_item[type]` is required on create and has no equivalent field on update at all — an
  item's type is fixed for its lifetime through this API; changing what kind of content it
  points at means deleting and recreating the item (docs:
  https://canvas.instructure.com/doc/api/modules.html).
- `module_item[content_id]` and `module_item[page_url]` are both create-only; update's parameter
  table has neither. Only `title`, `position`, `indent`, `external_url`, `new_tab`,
  `completion_requirement`, `published`, and `module_id` can change on an existing item — the
  content or page it points at cannot be repointed (docs:
  https://canvas.instructure.com/doc/api/modules.html).
- `module_item[content_id]`'s required-except list (`ExternalUrl`, `Page`, `SubHeader`) and
  `module_item[page_url]`'s required-for list (`Page`) partition the eight types in opposite
  directions; neither field is simply optional for every type (docs:
  https://canvas.instructure.com/doc/api/modules.html).
- `module_item[module_id]` moves an item between modules on update, but "The target module must
  be in the same course" — a cross-course move is not documented as possible through this field
  (docs: https://canvas.instructure.com/doc/api/modules.html).

**Source.** https://canvas.instructure.com/doc/api/modules.html, fetched 2026-09-10

### Requirements and prerequisites

**What Canvas does.** A completion requirement is set per module item, not per module:
`module_item[completion_requirement][type]` names the kind of requirement, gated by content
type — "'must_view': Applies to all item types," "'must_contribute': Only applies to
'Assignment', 'Discussion', and 'Page' types," "'must_submit', 'min_score': Only apply to
'Assignment' and 'Quiz' types," "'must_mark_done': Only applies to 'Assignment', 'Page', and
'AiExperience' types," and "Inapplicable types will be ignored." A module's own
`module[prerequisite_module_ids][]` and `module[require_sequential_progress]` are a separate,
module-level pair of gates layered on top of any item-level requirements.

**Endpoints.**

| Verb | Path | Purpose |
| --- | --- | --- |
| POST | `/api/v1/courses/:course_id/modules/:module_id/items` | Set a completion requirement when creating an item |
| PUT | `/api/v1/courses/:course_id/modules/:module_id/items/:id` | Change a completion requirement |
| POST | `/api/v1/courses/:course_id/modules` | Set a module's own sequencing and prerequisites |
| PUT | `/api/v1/courses/:course_id/modules/:id` | Change a module's sequencing and prerequisites |

**Parameters.**
- `module_item[completion_requirement][type]` — string. Allowed values: `must_view`,
  `must_contribute`, `must_submit`, `must_mark_done`.
- `module_item[completion_requirement][min_score]` — integer; "Required for completion_requirement
  type 'min_score'."
- `module[require_sequential_progress]` — boolean.
- `module[prerequisite_module_ids][]` — string (array).

**Traps.**
- `module_item[completion_requirement][type]`'s own literal Allowed-values list is exactly four
  entries — `must_view`, `must_contribute`, `must_submit`, `must_mark_done` — but the field's
  prose description above that list names `min_score` as a fifth requirement kind ("'must_submit',
  'min_score': Only apply to 'Assignment' and 'Quiz' types"), and the separate
  `module_item[completion_requirement][min_score]` parameter is documented "Required for
  completion_requirement type 'min_score'." `min_score` is clearly meant to be settable, but it
  does not appear in the field's own Allowed-values enumeration (docs:
  https://canvas.instructure.com/doc/api/modules.html). The same gap holds for `min_percentage`:
  the `CompletionRequirement` response object's own schema comment lists the `type` field as "one
  of 'must_view', 'must_submit', 'must_contribute', 'min_score', 'min_percentage',
  'must_mark_done'" and documents a matching `min_percentage` field ("minimum percentage required
  to complete (only present when type == 'min_percentage')"), but `min_percentage` is absent from
  both the create/update Allowed-values list and from this page's own
  `module_item[completion_requirement][...]` request parameters — there is no documented request
  parameter to set it (docs: https://canvas.instructure.com/doc/api/modules.html).
- `must_mark_done`'s prose scopes it to "'Assignment', 'Page', and 'AiExperience'" types, but
  `AiExperience` never appears in `module_item[type]`'s own Allowed-values list (`File`, `Page`,
  `Discussion`, `Assignment`, `Quiz`, `SubHeader`, `ExternalUrl`, `ExternalTool`) — a module item
  cannot be created with that type through this endpoint even though a completion requirement
  can name it (docs: https://canvas.instructure.com/doc/api/modules.html).
- "Inapplicable types will be ignored" — setting `must_contribute` on a `Quiz` item is accepted
  syntactically but, per this sentence, does nothing; there is no documented validation error for
  the mismatch (docs: https://canvas.instructure.com/doc/api/modules.html).
- `module[require_sequential_progress]` and `module[prerequisite_module_ids][]` are independent
  fields; nothing on the page states that one implies or requires the other. A module can gate
  entry by prerequisite modules without gating item order inside it, or the reverse (docs:
  https://canvas.instructure.com/doc/api/modules.html).

**Source.** https://canvas.instructure.com/doc/api/modules.html, fetched 2026-09-10

### Publishing a module, and what that does to its items

**What Canvas does.** `module[published]` and `module_item[published]` are two separate
booleans on two separate objects, each present only on its own Update endpoint's parameter
table. Marking a module item read or done is blocked on publication state: the mark-read
endpoint states "This endpoint cannot be used to complete requirements on locked or unpublished
module items." Re-locking students out of a module after its requirements change is not
automatic; it needs the dedicated relock call described in "Building a module."

**Endpoints.**

| Verb | Path | Purpose |
| --- | --- | --- |
| PUT | `/api/v1/courses/:course_id/modules/:id` | Publish or unpublish a module |
| PUT | `/api/v1/courses/:course_id/modules/:module_id/items/:id` | Publish or unpublish one module item |
| PUT | `/api/v1/courses/:course_id/modules/:module_id/items/:id/done` | Mark a module item done (or, via `DELETE`, not done) |
| POST | `/api/v1/courses/:course_id/modules/:module_id/items/:id/mark_read` | Fulfill a "must view" requirement directly |

**Parameters.**
- `module[published]` — boolean, update-only; "Whether the module is published and visible to
  students."
- `module_item[published]` — boolean, update-only; "Whether the module item is published and
  visible to students."

**Traps.**
- Neither `module[published]` nor `module_item[published]` appears on its object's Create
  endpoint — only Update. There is no documented way to publish a module, or a module item, in
  the same call that creates it (docs: https://canvas.instructure.com/doc/api/modules.html).
- Nothing on the page states that publishing a module publishes the items inside it, or that an
  unpublished module hides published items inside it — the two flags are documented completely
  independently of one another (docs: https://canvas.instructure.com/doc/api/modules.html).
- The `mark_read` endpoint's own note — "cannot be used to complete requirements on locked or
  unpublished module items" — means a student-facing completion call silently cannot satisfy a
  requirement until the instructor has published both the module and the item (docs:
  https://canvas.instructure.com/doc/api/modules.html).
- Re-locking is deliberately not automatic: "Adding progression requirements to an active course
  will not lock students out of modules they have already unlocked unless this action is
  called," naming the separate relock endpoint. Publishing a module, or editing its
  requirements, does not retroactively apply to students already inside it on its own (docs:
  https://canvas.instructure.com/doc/api/modules.html).

**Source.** https://canvas.instructure.com/doc/api/modules.html, fetched 2026-09-10

### Which tabs students see

**What Canvas does.** A course's navigation tabs are read back as a list of `Tab` objects, each
with a `type` (`internal` or `external`), a `position`, and a `visibility`, whose literal,
verbatim documented values are "public, members, admins, and none." A tab's `hidden` field is
"only included if true" in the response — a visible tab simply omits the key rather than
carrying `hidden: false`. Only two of a tab's fields can be changed through this API: its
`position` and whether it is `hidden`. "Home and Settings tabs are not manageable, and can't be
hidden or moved."

**Endpoints.**

| Verb | Path | Purpose |
| --- | --- | --- |
| GET | `/api/v1/courses/:course_id/tabs` | List navigation tabs for a course |
| PUT | `/api/v1/courses/:course_id/tabs/:tab_id` | Hide, show, or reposition one tab |

**Parameters.**
- `include[]` — string, list-only. Allowed values: `course_subject_tabs`.
- `position` — integer, update; "The new position of the tab, 1-based."
- `hidden` — boolean, update.
- `visibility` — string, response field only. Allowed values (as documented): `public`,
  `members`, `admins`, `none`.
- `type` — string, response field only. Values shown: `internal`, `external`.

**Traps.**
- `hidden` is "only included if true" in the response — code that reads `tab["hidden"]` without
  a default will fail on every tab that is currently visible, since the key is absent rather
  than `false` (docs: https://canvas.instructure.com/doc/api/tabs.html).
- `visibility` and `hidden` answer different questions and can combine: a tab whose computed
  `visibility` is `admins` is not the same thing as one an admin has manually set `hidden:
  true` — an admins-only tab can also be hidden on top of that (docs:
  https://canvas.instructure.com/doc/api/tabs.html).
- "Home and Settings tabs are not manageable, and can't be hidden or moved" — a `PUT` naming
  either of those two tabs' ids is documented to be refused, unlike any other tab (docs:
  https://canvas.instructure.com/doc/api/tabs.html).
- The list endpoint accepts an account, course, group, or user id; the update endpoint accepts
  only a course id. There is no documented way to hide or reposition a tab for a group or a user
  context through this API — only to list one (docs:
  https://canvas.instructure.com/doc/api/tabs.html).

**Source.** https://canvas.instructure.com/doc/api/tabs.html, fetched 2026-09-10

### Copying a course into a new term, with its dates shifted

Used by `course-copy`. Evidence: the research notes of 2026-11-29 and instructure/canvas-lms
master, cited per line; master is not any institution's deployed version.

**What Canvas does.** A course copy is a content migration created on the TARGET course with
`migration_type=course_copy_importer` and `settings[source_course_id]`. With no `select`,
`copy` or `selective_import`, everything is copied, and the job is queued at once (source:
`app/controllers/content_migrations_controller.rb#update_migration`). The caller needs to add
content in the target and to read the source as a teacher would (docs:
https://canvas.instructure.com/doc/api/content_migrations.html). The response is the migration:
`id`, `migration_type`, `workflow_state` (`pre_processing`, `pre_processed`, `running`,
`waiting_for_select`, `completed`, `failed`), `progress_url` and `migration_issues_url` (docs:
https://canvas.instructure.com/doc/api/content_migrations.html). Watch the job at
`progress_url` (`queued`, `running`, `completed`, `failed`; docs:
https://canvas.instructure.com/doc/api/progress.html). Then read its issues: each has an
`issue_type` of `todo`, `warning` or `error`.

Dates move only when `date_shift_options[shift_dates]` is true. Each date is moved by
`shift_date` (source: `app/models/importers/course_content_importer.rb#shift_date`). It takes
the date's local day in the shift time zone. It then scales the day's place in the old term
onto the new one (`new_start + round(new_length * (day - old_start) / old_length)`, Ruby
rounding, half away from zero). Next it moves to the substituted weekday, or else the date's
own, going forward and then back a week unless that falls before `new_start`. The local clock
time is kept, to the minute. Dates outside the old term land outside the new one. Only items
this migration imported are shifted (source:
`app/models/importers/course_content_importer.rb#adjust_dates`):
- assignments: `due_at`, `lock_at`, `unlock_at`, `peer_reviews_due_at`;
- classic quizzes: `due_at`, `lock_at`, `unlock_at`, `show_correct_answers_at`,
  `hide_correct_answers_at`;
- discussions and announcements: `delayed_post_at`, `lock_at`, `todo_date`;
- calendar events: `start_at`, `end_at`, `all_day_date`;
- modules: `unlock_at`;
- pages: `todo_date`, `publish_at`, `lock_at`, `unlock_at`;
- files and folders: `lock_at`, `unlock_at`;
- the imported assignment overrides.

The course's own start and end are set only if blank.

**Endpoints.**

| Verb | Path | Purpose |
| --- | --- | --- |
| POST | `/api/v1/courses/:course_id/content_migrations` | Start the copy into this course |
| GET | `/api/v1/courses/:course_id/content_migrations` | The course's migrations: a copy still under way, or one already completed |
| GET | `/api/v1/courses/:course_id/content_migrations/:id` | The migration's state; `include[]=audit_info` adds what it stored |
| GET | `/api/v1/progress/:id` | The job's progress, from `progress_url` |
| GET | `/api/v1/courses/:course_id/content_migrations/:content_migration_id/migration_issues` | What went wrong or needs review |

**Parameters.**
- `migration_type` - string, required: `course_copy_importer`.
- `settings[source_course_id]` - the course to copy from.
- `date_shift_options[shift_dates]` - boolean.
- `date_shift_options[old_start_date]`, `[old_end_date]`, `[new_start_date]`,
  `[new_end_date]` - dates, `YYYY-MM-DD`.
- `date_shift_options[day_substitutions][X]` - integer: move what was on weekday X to this
  weekday (0 Sunday to 6 Saturday).
- `date_shift_options[time_zone]` - not on the docs page, but kept by
  `set_date_shift_options` and used for the day and clock time (source:
  `app/models/content_migration.rb#set_date_shift_options`). Without it Canvas uses the root
  account's zone (source: `app/models/importers/course_content_importer.rb#shift_date_options`).
- `include[]=audit_info` on the show endpoint - not on the docs page; adds `audit_info` with
  the stored `migration_settings`, including `date_shift_options` (source:
  `lib/api/v1/content_migration.rb#content_migration_json`).

**Traps.**
- A missing or unparsable date is not refused. A missing old date silently becomes the
  TARGET course's start or end, and a missing new end date is inferred. If any of the four is
  still missing, `shift_date` returns every date unchanged. An end before its start is
  silently dropped first (source:
  `app/models/importers/course_content_importer.rb#remove_bad_end_dates!`). Validate all four
  before sending.
- A date step that fails is caught. The migration still ends `completed`, with only the
  warning "Couldn't adjust the due dates.", or "Couldn't adjust dates on assignment %{name}
  (ID %{id})" for one assignment (source:
  `app/models/importers/course_content_importer.rb#adjust_dates`). Read the issues, and check
  the dates yourself. The text is translated, so a non-English Canvas may word it differently.
- A copy queued but not yet run adds nothing yet, so the target still reads empty. List the
  target's migrations first, or a second copy can be queued behind the first; any unfinished
  migration, whatever its `migration_type`, is still to land.
- Section, student and group due dates are not copied at all. The exporter writes only Mastery
  Paths (`Noop`) overrides (source: `lib/cc/assignment_resources.rb#create_canvas_assignment`).
  A copied assignment has only its "Everyone" dates.
- A copy merges into what the target holds and never clears it. Copying into a course with
  content can duplicate it, and a second copy of the same source re-shifts what it touches.
- The create response and the plain show read expose `migration_type`, `settings`
  (`source_course_id`, `source_course_name`) and `progress_url`, but not the date options
  (source: `lib/api/v1/content_migration.rb#content_migration_json`). A generic read-back can
  prove the migration type and nothing about the dates.

**Source.** https://canvas.instructure.com/doc/api/content_migrations.html, fetched 2026-11-29

### Reading every date in a course

Used by `course-check`. Evidence: the research notes of 2026-11-29, cited per line.

- Assignments: `GET /api/v1/courses/:course_id/assignments?include[]=all_dates` adds
  `all_dates`, with one entry for the base dates (`base: true`) and one per override with its
  `title`. It also gives `published`, and `has_overrides` only to a caller with manage rights,
  which a teacher of a concluded course lacks (docs:
  https://canvas.instructure.com/doc/api/assignments.html; source:
  `lib/api/v1/assignment.rb#assignment_json`). So decide "has section or student dates" from
  `all_dates`. `override_assignment_dates=false` returns each assignment's base dates; by default
  a teacher sees a top-level date with overrides applied, such as the latest section date (docs:
  https://canvas.instructure.com/doc/api/assignments.html; source:
  `app/controllers/assignments_api_controller.rb#index`, `lib/assignment_override_applicator.rb#assignment_overridden_for`).
  Over 25 overrides, `all_dates` is
  empty and `all_dates_count` gives the number (source: `lib/api/v1/assignment.rb#ALL_DATES_LIMIT`).
  The peer review date is returned as `peer_reviews_assign_at`, and only for automatic peer
  reviews (source: `lib/api/v1/assignment.rb#extract_peer_review_params`).
- Calendar events: `GET /api/v1/calendar_events?type=event&context_codes[]=course_N&all_events=true`
  lists every event regardless of dates, with `start_at` and `end_at` (docs:
  https://canvas.instructure.com/doc/api/calendar_events.html).
- Announcements: `GET /api/v1/courses/:course_id/discussion_topics?only_announcements=true`,
  with `delayed_post_at` (docs: https://canvas.instructure.com/doc/api/discussion_topics.html).
- Pages: the page JSON has `page_id`, `published`, `todo_date` and `publish_at`. It has no
  `lock_at` or `unlock_at` (source: `lib/api/v1/wiki_page.rb#wiki_page_json`).
- Classic quizzes: a graded quiz has an `assignment_id`, and its due, lock and unlock dates are
  its assignment's. `show_correct_answers_at` and `hide_correct_answers_at` are shifted by a copy
  (source: `app/models/importers/course_content_importer.rb#adjust_dates`) but `course-check`
  lists them as not checked.
- Not readable as dates at all: dates typed into page, assignment or syllabus text, and the
  settings inside New Quizzes or an LTI tool.

## What class covers: reads used by class-outlook

Evidence: the research notes of 2026-11-29 (canvas-lms master 1c9f0bb), cited per line.

- Modules: `GET /api/v1/courses/:course_id/modules?include[]=items&include[]=content_details&per_page=100`
  (docs: https://canvas.instructure.com/doc/api/modules.html). Canvas inlines `items` only for a
  module with 100 or fewer visible items; over that the key is absent and `items_count` says how
  many (source: `lib/api/v1/context_module.rb#module_json`). The only module date is `unlock_at`;
  a teacher's listing has no `state` and carries `published`. A module item's `content_details`
  dates are the caller's overridden dates, so for a teacher the latest section date: take dates
  from the assignment's `all_dates` entry with `base: true` instead.
  A Quiz or Discussion item's `content_id` is the quiz or topic id, not an assignment id; the
  assignment is the quiz's `assignment_id` or the topic's `assignment_id`.
- Calendar events: `GET /api/v1/calendar_events?type=event&context_codes[]=course_N&start_date=S&end_date=E&per_page=100`
  (docs: https://canvas.instructure.com/doc/api/calendar_events.html). Send both bounds, as `Z`
  instants (a lone past `start_date` runs to the end of today); matching is overlap, inclusive at both
  ends. A course event with section children is returned as a `hidden: true` parent plus the
  children, so drop the parent. All-day events carry `all_day_date`. Office-hour slots carry
  `appointment_group_id` (source: `app/controllers/calendar_events_api_controller.rb#index`,
  `lib/api/v1/calendar_event.rb#calendar_event_json`).
- Classic quizzes: `GET /api/v1/courses/:course_id/quizzes` has `quiz_type` (`assignment` is a
  graded quiz), `question_count` and `assignment_id` (docs: https://canvas.instructure.com/doc/api/quizzes.html).
  A New Quiz is not in that list: it is an assignment with `is_quiz_lti_assignment: true`
  (source: `lib/api/v1/assignment.rb#assignment_json`); its questions are not readable.
- Syllabus: `GET /api/v1/courses/:id?include[]=syllabus_body` is HTML, prose only (source:
  `lib/api/v1/course.rb`).
- Assignments have no "visible to students since" date; `created_at` is the copy time in a copied
  course, so "introduced this week" uses `unlock_at`, the module's `unlock_at`, or the due date
  (source: `lib/api/v1/assignment.rb#assignment_json`).

### Moving dates for holidays and a new class time

Used by `course-reschedule`. Evidence: the research notes and hostile review of 2026-11-29, cited
per line; master is not any institution's deployed version.

**One date PUT per object.** Send full ISO 8601 with `Z` or an offset: a time with no zone is read
in the requesting user's zone (docs: https://canvas.instructure.com/doc/api/assignments.html).
- An assignment, including a graded classic quiz, a graded discussion and a New Quiz:
  `PUT /api/v1/courses/:course_id/assignments/:id` with `assignment[due_at]`, `[unlock_at]`,
  `[lock_at]`. Canvas copies a graded quiz's dates to the quiz, and a graded topic reads the
  assignment's (source: `app/models/quizzes/quiz.rb#update_assignment`,
  `app/models/abstract_assignment.rb#update_submittable`). Write the assignment once, never also
  the quiz.
- An ungraded classic quiz (`assignment_id` null): `PUT /api/v1/courses/:course_id/quizzes/:id`
  with `quiz[due_at]`, `[unlock_at]`, `[lock_at]` (docs: https://canvas.instructure.com/doc/api/quizzes.html).
- An ungraded discussion: `PUT /api/v1/courses/:course_id/discussion_topics/:topic_id` with
  `delayed_post_at` and `lock_at` (docs: https://canvas.instructure.com/doc/api/discussion_topics.html).
- A module: `PUT /api/v1/courses/:course_id/modules/:id` with `module[unlock_at]` alone; leave
  out `published`, which would also publish or unpublish its items (docs:
  https://canvas.instructure.com/doc/api/modules.html).

**Traps.**
- Writing a date on an unpublished ungraded discussion publishes it: a changed `delayed_post_at`
  or `lock_at` sets the topic active. Send `published` with its current value in the same body;
  Canvas then restores an unpublished topic, and the guard's read-back proves it (source:
  `app/controllers/discussion_topics_controller.rb#process_future_date_parameters`,
  `app/controllers/discussion_topics_controller.rb#process_published_parameters`).
- The guard reads the object back with the assignment's default `override_dates`, so for a
  teacher the top-level date is the latest section date, not the base date just written, and a
  correct write reads as a mismatch (exit 3). Write only assignments with no section or student
  dates (docs: https://canvas.instructure.com/doc/api/assignments.html, `all_dates`,
  `override_assignment_dates`).
- A due or lock time of exactly 00:00:00 is changed to 23:59:59, so a new time of midnight never
  reads back equal (source: `gems/canvas_time/lib/canvas_time.rb#fancy_midnight`).
- A date write on a discussion topic that was closed for comments by hand (`locked` true)
  unlocks it, because the date handling re-derives the lock from `lock_at` and the guard's
  read-back cannot see `locked` (source:
  `app/controllers/discussion_topics_controller.rb#process_future_date_parameters`). Skip such
  topics. Source reading, not yet confirmed on a live instance.
- Changing `due_at` on an assignment with `only_visible_to_overrides` true resets that flag
  unless the request resends it (source: `lib/api/v1/assignment.rb#handle_only_visible_to_overrides!`).
- Students are emailed "due date changed" for each published assignment whose `due_at` changes,
  while the course is published and in term; `notify_of_update` does not stop it (source:
  `app/models/broadcast_policies/assignment_policy.rb#should_dispatch_assignment_due_date_changed?`).
- An assignment in a closed grading period is refused by Canvas (`in_closed_grading_period`), and
  `has_submitted_submissions` says an earlier due date can make a submission late (docs:
  https://canvas.instructure.com/doc/api/assignments.html).
- A copy shifts `show_correct_answers_at` and `peer_reviews_assign_at`; a reschedule leaves them,
  so a due date moved past one would show answers or assign reviews early.

**Holidays to suggest.** `GET /api/v1/courses/:course_id/blackout_dates` lists a course's
blackout dates (docs: https://canvas.instructure.com/doc/api/blackout_dates.html). It is a read
that may suggest holidays; `course-reschedule` never writes them. Whether it answers in a course
without pacing is unconfirmed.

**Source.** https://canvas.instructure.com/doc/api/assignments.html, fetched 2026-11-29

### Appointment groups (Scheduler)

Used by `appointment-group`. Evidence: the research notes of 2026-11-29 and instructure/canvas-lms
master, cited per line; nothing here was run against a live Canvas, and master is not any institution's
deployed version.

**What Canvas does.** An appointment group is a bundle of time slots that students sign up for
(office hours, presentation times). It is not a calendar event: the group is a separate object, and
each slot and each reservation is a calendar event whose context is the group. "Both time slots and
reservations of time slots are stored as Calendar Events" (docs:
https://canvas.instructure.com/doc/api/appointment_groups.html). A group starts `pending`, invisible
to students; publishing makes it `active` and cannot be undone (docs: the same page; source:
`app/models/appointment_group.rb`, which has a `publish` event on `pending` only). There is no copy
endpoint (source: `config/routes.rb`, the `appointment_groups` scope) and no evidence a course copy
carries groups (source: the exporter and importer under `lib/cc` and `app/models/importers` never
mention appointments), so duplicating one means creating it again from a read of the old one.

**Endpoints.**

| Verb | Path | Purpose |
| --- | --- | --- |
| GET | `/api/v1/appointment_groups?scope=manageable` | The groups the instructor manages; the default scope `reservable` is the student view |
| GET | `/api/v1/appointment_groups/:id` | One group with all its slots, past ones too for a manager; `include[]=child_events` adds reservations |
| POST | `/api/v1/appointment_groups` | Create a group, with its first slots |
| PUT | `/api/v1/appointment_groups/:id` | Edit a group, add slots, publish |
| DELETE | `/api/v1/appointment_groups/:id` | Delete the group, its slots and reservations, with `cancel_reason` |
| PUT | `/api/v1/calendar_events/:slot_id` | Change one slot's times (see the traps: this is silent) |
| DELETE | `/api/v1/calendar_events/:slot_id` | Remove one slot and its reservations, with `cancel_reason` |

**Parameters** (create and update, all under `appointment_group[...]`).
- `context_codes[]` - string, required on create: `course_N`. Never send it on an update: it adds
  contexts (source: `app/controllers/appointment_groups_controller.rb#update`).
- `sub_context_codes[]` - string: `course_section_N` entries, or one `group_category_N` for group
  sign-up.
- `title`, `description`, `location_name`, `location_address` - string.
- `publish` - boolean, default false.
- `participants_per_appointment` - integer, null means unlimited.
- `min_appointments_per_participant`, `max_appointments_per_participant` - integer.
- `new_appointments[X][]` - a start and an end per slot, X any index.
- `participant_visibility` - `private` (default) or `protected`.
- `allow_observer_signup` - boolean, default false; refused unless the account allows observers in
  appointment groups.
- `cancel_reason` - on either DELETE; send it as the JSON body (`{"cancel_reason": "..."}`), because a
  space in the path or query is refused by the guard.

**Traps.**
- `publish` is read differently by the two verbs: create accepts any boolean form, update compares the
  value to the string `"1"`. `true` on a PUT is silently ignored and the group stays `pending`
  (source: `app/controllers/appointment_groups_controller.rb#update`). Prove it by reading
  `workflow_state`.
- `sub_context_codes` cannot be changed after creation, and `context_codes` can only be added to. A PUT
  that sends them returns 200 with the object unchanged (source:
  `app/models/appointment_group.rb#update_contexts_and_sub_contexts`). A group-category sign-up can only
  be chosen at creation, with exactly one course and one category.
- A new group given section codes that cover none of a course's sections gets every section of that
  course, so `sub_context_codes` can read back longer than sent (same source).
- `new_appointments` on a PUT only adds. A pair missing a start or an end is dropped without an error,
  and slots may not overlap (source: `app/models/appointment_group.rb#new_appointments=`). An empty
  `new_appointments` on an active group still notifies everyone, so omit it when there are no adds.
- Removing the last slot deletes the whole group (source:
  `app/controllers/calendar_events_api_controller.rb#destroy`), so replace slots by adding first, or by
  removing only the old slots a new one overlaps, and keep one slot at every step.
- Changing a slot's time with `PUT calendar_events/:slot_id` moves a booked student's appointment and
  tells nobody: the locked reservations are updated with `update_all`, and the date-change notice skips
  Scheduler slots (source: `app/models/calendar_event.rb`, `LOCKED_ATTRIBUTES`). A change of time is a
  removal (students told, with `cancel_reason`) plus an add.
- Strings without an offset in `new_appointments` are read in the requesting user's profile time zone,
  else the account's (source: `app/controllers/application_controller.rb#set_time_zone`). Send explicit
  UTC instants, worked out in the instructor's zone; a local time a daylight-saving change skips or
  repeats has no single instant.
- Lowering `participants_per_appointment` below existing sign-ups evicts no one; it only refuses new ones.
  A slot may carry its own limit that overrides the group's (source:
  `app/models/calendar_event.rb#participants_per_appointment`); a copy does not carry it.
- Adding slots to an active group notifies every eligible student, and publishing does too; editing
  title or limits does not; deleting an active group notifies them with `cancel_reason`; nobody is
  notified about the group while the course is unpublished (source: `app/models/appointment_group.rb#set_broadcast_policy`);
  but removing a booked slot tells its students whatever the course state (source:
  `app/models/calendar_event.rb`, the `appointment_deleted_for_user` notification has no such check).
- Update does not check that a course is concluded; create does (source: the same controller).

**Read-back.** A POST or PUT that adds slots returns them as `new_appointments`, and the guard's own
read-back is a GET that includes `appointments` and `workflow_state`; but the names differ from what was
sent (`new_appointments`, `publish`), so a name-for-name read-back proves only the same-name fields: `title`, `description`, `location_name`, `location_address`,
`participants_per_appointment`, `min_`/`max_appointments_per_participant`, `participant_visibility`,
`context_codes`, `sub_context_codes`, `participant_type` (`User` for sections, `Group` for a group
category) and `workflow_state`. `publish` and `new_appointments` come back as nothing: prove publishing
by `workflow_state` and the slots by `GET appointment_groups/:id`, whose `appointments` carry `id`,
`start_at`, `end_at`, `child_events_count` (the bookings) and `participants_per_appointment` (the
effective limit), compared as instants (source: `lib/api/v1/calendar_event.rb#appointment_group_json`).

**Permissions.** The instructor needs `manage_calendar` in the course; a section-limited teacher manages
only groups whose sections they can see (source: `app/models/appointment_group.rb`, `set_policy`). The
API does not check the account's Scheduler setting, which controls only the web UI.

**Source.** https://canvas.instructure.com/doc/api/appointment_groups.html and
https://canvas.instructure.com/doc/api/calendar_events.html, fetched 2026-11-29

### Where Canvas serves a created group, group category and late policy

Three creates are not read at "the POST path plus the new id". The API guard's read-back
(`READ_ELSEWHERE` in `canvas_api_guard.py`) follows Canvas's routes, found when a correct write
ended `WRITE STATUS UNCERTAIN` on a live sandbox.

- `POST /api/v1/courses/:course_id/group_categories` is read at `GET /api/v1/group_categories/:id`
  (`resources :group_categories, except: [:index, :create]`).
- `POST /api/v1/group_categories/:group_category_id/groups` is read at `GET /api/v1/groups/:id`
  (`resources :groups`).
- The late policy is a singular resource, `GET`/`POST`/`PATCH /api/v1/courses/:course_id/late_policy`,
  with no id to read back, and Canvas wraps it: `{"late_policy": {...}}` on `GET` and on the `POST`
  response (`LatePolicySerializer`, `root :late_policy`). A body of `{"late_policy": {...}}` is
  therefore compared against the inner object.

**Source.** `config/routes.rb`, `app/controllers/late_policy_controller.rb` and
`app/serializers/late_policy_serializer.rb` in https://github.com/instructure/canvas-lms (master),
fetched 2026-11-29. These are source facts, not documented parameters, so `sources.md` has no entry.

### Rich text reads back with the account's mobile overrides added

Every rich-text field Canvas returns over the API (assignment `description`, page `body`, discussion
`message`, quiz `question_text`, and the like) is prefixed with one `<link rel="stylesheet" href="...">` per mobile
CSS override of the account's brand config and followed by one `<script src="..."></script>` per mobile
JS override. They are added on the way out and are not stored, so compare a read-back after removing
them. A page create returns `page_id` and `url` but no `id`; read it with
`GET /api/v1/courses/:course_id/pages/page_id:<page_id>`.

**Source.** `lib/api.rb` (`api_user_content`) and `lib/api/html/content.rb` (`add_overrides_to_html`) in
https://github.com/instructure/canvas-lms (master), and the pages API notes in
`app/controllers/wiki_pages_api_controller.rb`, fetched 2026-11-29.
