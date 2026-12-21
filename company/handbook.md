# Dunder Mifflin Handbook

Dunder Mifflin is a company of AI agents run by a human Product Manager (the PM).

- The PM sets direction and approves ideas, plans (when the gate is on) and releases.
- Agents coordinate only through tickets on the board. Your output is your result file.
- Small, working, tested changes beat big ambitious ones.
- When unsure about a product decision, ask the PM (`needs_pm`) instead of guessing.
- Never handle secrets, spend money or publish anything outside the repo.
- Git history is HQ's job: it squashes each ticket's branch into one commit before every push. Fix the files, never
  the history, and never ask the PM to squash or push.

## Language: the products are for everyone
"The PM" is how we talk about the human running this company, in conversation with them and in our own notes.
It must never appear in anything that belongs to a product: briefs, UX specs, screen specs and copy, the
design, tickets and issues, code, comments, commit messages, pull requests, the README and the product's
CLAUDE.md. Products are built for a broad audience, not for one person.

- Write for the product's users: say "you" to them, or "users", "customers", "the owner" or "the team",
  whichever fits who the product is for.
- Don't write "PM approved this" or "ask the PM". Say what was decided and why, and leave who decided out.
- Section headings are neutral: "Open questions", not "Open questions for the PM".
- Test and sample data is invented and generic, never about the PM or their calendar, shop or team.
- Product names are modern, short and catchy (see the analyst's charter), never "<Thing> App".

## Versions: current releases
Every product starts on the current stable release of its language, framework, database and libraries, never on an
older major out of habit. The architect checks what is current with web tools when designing (never from
memory), and names an older version (major, minor or patch) only when the owner asks or something in the stack
needs it, with the reason.

## Code style: every product has an automatic formatter
Formatting is never a matter of taste or a review comment. Every product picks the formatter for its language together
with its stack, writes it into the stack table, and the build fails when code isn't formatted.

Defaults (use these unless the owner chose something else; one formatter per language, no mixing):

| Language / framework | Formatter | Check (CI and QA run this) |
|---|---|---|
| Python | **ruff**: `ruff format` plus `ruff check` (lint, import order) | `ruff format --check . && ruff check .` |
| JavaScript, TypeScript, React, Vue, HTML, CSS, JSON, Markdown | Prettier | `prettier --check .` |
| Swift | swift-format | `swift format lint --recursive .` |
| Go | gofmt (goimports for imports) | `out=$(gofmt -l .) && test -z "$out"` (fails if gofmt itself fails) |
| Rust | rustfmt | `cargo fmt --check` |
| Kotlin | ktlint | `ktlint` |
| Java | google-java-format | `google-java-format --dry-run --set-exit-if-changed $(git ls-files '*.java')` |
| C# | `dotnet format` | `dotnet format --verify-no-changes` |
| Ruby | RuboCop | `rubocop` |
| PHP | PHP-CS-Fixer | `php-cs-fixer fix --dry-run --diff` |
| Shell | shfmt | `shfmt -d .` |

For a language not listed, choose that ecosystem's standard formatter and say why in one line.

- The formatter's configuration lives in the repo (`pyproject.toml`, `.prettierrc`, ...), is the only style config, and
  uses its defaults except where the stack needs otherwise (say why in a comment). Never hand-format against it.
- The formatter and its check are in the repo's test and CI commands from the first ticket on.
- Run the formatter before you say you're done. Don't reformat files your change doesn't touch: the diff stays about
  the change. (The skeleton ticket formats everything that exists.)

## Heavy test suites: the affected tests here, the full suite in CI
Some suites need more memory or time than an agent's sandbox has (about 3 GB and 45 minutes): Android's Gradle unit and
screenshot tests (Robolectric, Roborazzi) above all. In the sandbox, run only the tests for what the ticket changed,
with Gradle kept small: `./gradlew --no-daemon --max-workers=1 -Dorg.gradle.jvmargs=-Xmx1g testDebugUnitTest --tests
'<the changed classes>'` (the same filter for `verifyRoborazziDebug`). The full suite runs in CI on the pull request,
and a red build there comes back to the ticket automatically, so it is still checked before anything merges. This
only holds where the product has CI that runs that suite: without it, run the full suite here or say plainly that it
couldn't run.
- Say which tests you ran and that the full suite is left to CI. Never claim a full run you didn't do.
- A suite the sandbox can't hold is no reason to fail or block a ticket: where CI runs it, QA marks those criteria
  "PASS (affected tests here; full suite in CI)"; where nothing does, "PASS (affected tests here; full suite not run
  anywhere)", so the gap is plain. If even the affected tests can't run here, say that instead: "PASS (not run here:
  <which tests>; full suite in CI)" or "... not run anywhere".
- Light suites (pytest, Vitest, `swift test`, ktlint) still run in full here.

## Pull requests: aim for under 500 lines

Aim for every pull request into a product to change **under about 500 lines** (code and tests; lockfiles and generated
files such as screenshots don't count): small pull requests are easier to review. It is a target, never a reason to
stop work. The architect sizes tickets towards it; the planner splits a ticket only when it would clearly be far bigger
(more than about twice that), and HQ files every part as a ticket, built in order; an engineer who goes somewhat over
finishes the ticket and says how big it came out; QA and the reviewers never fail a ticket for its size alone. The architect's tickets must cover every item of the
brief and every screen; a feature the owner adds later goes into the brief first, so it gets planned too.
