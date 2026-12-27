# Briefing selection audit

## Frozen protocol v1

Freeze these [rules](brief_rules.py) before constructing the synthetic holdout.
Use one authorized local snapshot and the same task and reference inventory
for both arms. Evaluate every fully observed task once. No tuning, ranking,
clipping, lookup or assignment changes.

1. Replay the current title-only selector's captured matches before audience
   filtering. This checkout has no runnable title-only briefing selector.
   For the synthetic baseline, match any configured keyword against whole
   case-folded alphanumeric words of the title. Punctuation and underscores
   separate words.
2. When both the task and reference list paths, replace that reference's
   title match with a test for any ownership overlap. Use the dispatcher's
   case-sensitive write declarations against literal repository filenames.
   Otherwise retain its title match. Never infer a rename or match a basename
   alone. A known empty list differs from an unknown input.
3. Intersect both sets with the exact pre-approved references for this task.
   Count would-be scope violations blocked here separately from any violations
   in the final sets. Neither selector can authorize an audience.
4. Score the final sets against separately supplied complete labels. Count
   missed relevant and falsely included references per task, and sum rendered
   reference bytes once per selected reference per task. Report coverage
   and the same measures by fixed challenge (vague title, shared filename,
   renamed code, irrelevant keyword or other). Publish only aggregates.
