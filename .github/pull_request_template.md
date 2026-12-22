## What and why

<!-- What changes, and the reason. Link the issue if there is one. -->

## How it was tested

<!-- Commands run and what you saw, e.g. `cd backend && pytest tests -q` → N passed. For extension changes, what you clicked in Chrome. -->

## Checklist

- [ ] Tests added or updated for the behaviour that changed
- [ ] No secrets, `.env` values or `extension_private_key.pem` in the diff
- [ ] `extension/env.js` still has `USE_LOCAL_BACKEND = false`
- [ ] New source files start with the Apache-2.0 copyright header
- [ ] Database change? A new Alembic migration, and it downgrades
- [ ] Extension release? `manifest.json` version bumped and the tag will match it
