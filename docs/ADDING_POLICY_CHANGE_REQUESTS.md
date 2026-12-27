# Adding a policy change request

Policy releases are immutable once locked. A claim selects exactly one release from `policies/registry.yaml` using its admission date. Keep the current rule files and wording PDF in their version directory; never replace an older version’s wording with the new policy-year PDF.

## Release steps

1. Capture the approved change request and its effective date. Confirm whether the change applies to each product and identify every rule the engine must support.
2. Create a draft from the latest product version:

   ```powershell
   python scripts/manage_policy_versions.py create smart --effective-from 2028-01-01
   ```

   The command creates the next version directory, copies that version’s rules, clauses, and wording PDF, and closes the prior date range in the registry.
3. Replace the draft’s `wording.pdf` with the approved wording for that product and version. The upload flow refuses to overwrite a filename that already contains different content. Keep the previous version’s PDF in its existing folder.
4. Update the draft `rules.yaml` and `clauses.json`. Each configured rule must be supported in `copilot/plan_rules.py` and every clause citation must match the version’s evidence. Unknown rule fields are treated as unresolved and force a query until implementation exists.
5. Add unit cases for the new behavior, unchanged pre-effective-date behavior, and the boundary dates. Run the gold eval and `python -m eval.m7_eval`.
6. Review the draft and lock it by file hash, then check the release registry:

   ```powershell
   python scripts/manage_policy_versions.py lock
   python scripts/manage_policy_versions.py check
   ```

`check` fails on edited locked files, missing version files, and gaps or overlaps in effective dates. Do not use `lock` to bless a changed release: restore the released files and create a new version instead.
