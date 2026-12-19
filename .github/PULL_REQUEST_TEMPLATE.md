## Summary

<!-- What changed and why. Link related issues with "Closes #123". -->

## Checklist

- [ ] Branch targets `dev` (or `main` only for a release/hotfix)
- [ ] Unit tests pass locally: `python -m unittest discover -s tests`
- [ ] New or changed behavior has tests
- [ ] No secrets, tokens or private data added
- [ ] Security checks reviewed: input validation, auth/passcode, moderation and ban logic, rate limits
- [ ] Relay checks reviewed: `ENAID_API_URL`, fallback mirrors, no credential leakage in `relay/` or `mirror/`
- [ ] README / docs updated if user-facing behavior changed
