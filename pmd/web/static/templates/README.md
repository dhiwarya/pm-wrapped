# Onboarding templates

## Team

Fill in either [people.md](people.md) or [people.csv](people.csv). Paste it into the Project team field or upload the file before starting onboarding. The Name column is required. GitHub username, Role and Other names are optional. Enter alternate spellings from your documents or WBS as a comma-separated list. In CSV, quote a cell that contains a comma.

## Work breakdown structure

Replace the example rows in [wbs.csv](wbs.csv) and put the file in a project source repository for onboarding to find. Keep the required headers `key`, `title`, `gate`, `owner`, `start`, `finish` and `status`. Use one unique task key per row and use the project's gate keys. An owner can be a display name, an Other names entry, or a GitHub username with or without `@`.

Use `NOT_STARTED`, `IN_PROGRESS`, `DONE`, `BLOCKED` or `DEFERRED`. Use one date format throughout the file. The supported formats are `YYYY-MM-DD`, `DD/MM/YYYY`, `MM/DD/YYYY`, `D MMM YYYY` and `D MMMM YYYY`. The template uses `YYYY-MM-DD`. Enter predecessor task keys in the optional `depends_on` column, separated by semicolons when there are several.

## Pull request links

In Settings → Project → Reading, set the Task-key pattern to a regular expression that matches your keys, such as `\bT-\d+\b`. Put the task key in the PR title or body, for example `T-12 Build sign-in`. For a branch such as `feature/T-12-login`, repeat the key in the PR title or body. The branch-to-unit pattern reads branch names separately.

PM Dash shows matched task keys on PRs, links GitHub items in the same project that share a task key, and can include matching PRs in gate evidence. Keep the task status current in the WBS. PM Dash reads it from the CSV.
