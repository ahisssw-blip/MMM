# QA test report

## Results

- **15 offline integration tests** cover schema creation and migration, payment deduplication, conditional/replayed admin decisions, authorization, Markdown-safe message forwarding, TxID limits, broadcast progress and blocked-user state, `/start`, `/help`, support/end callback routes, exact welcome copy, and channel-button ordering.
- The complete test suite passed in **five consecutive iterations** after the module split: **75/75 test executions passed**.
- Ruff unused-import/static-name checks passed.
- `compileall` passed for the entry point and all application/test modules.
- The supplied advanced database schema was migrated on a disposable copy. The uploaded `database.db` was not modified.
- The release archive was extracted and validated separately; the live `config.json` and `database.db` are intentionally excluded.

## Test scope

Telegram calls were mocked; no bot token was supplied and no live Telegram API requests were made. This validates local handler/database logic, not Telegram service availability or the contents/permissions of the production bot account.

## UI preservation choice

The existing menu labels, message text, callback IDs, and keyboard row order were preserved. The supplied screenshot does not display separate Support/End/arrow-key rows; adding new visible controls would change that UI. Their existing callback handling remains in the code, but new visible rows were not introduced under the strict no-layout-change constraint.

## Broadcast recovery note

Progress is stored after each recipient and resumed at the next checkpoint. A process crash in the interval after Telegram accepts a message but before SQLite saves that checkpoint can result in that one recipient receiving a duplicate on resume; Telegram sends and a local SQLite transaction cannot be made atomic together.
