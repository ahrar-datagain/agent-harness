# Build with the task in mind

Find the shared interaction and all its consumers before adding a component.
Root the design in the evidence the operator actually needs. Keep useful
checks before consequential actions. Reuse validated preferences and
workflows for choices that vary by role or organization.

Use the [interaction review](review-person.md) for action groups, interrupted
work, visual hierarchy, keyboard access, terms and recovery. Trace loading,
empty, unavailable and partial states through the actual API response and
the next reader. Check a single record, a mixed selection and all matches
where applicable. Preserve permissions, data boundaries and explicit scope.

## Migrate by interaction

1. Find the existing component, alternate implementations and current owners.
   `harness ux inventory --patterns PATTERNS --root ROOT` gives counts. Add
   `--paths` only in a private review. See the [example catalog](example/patterns.json).
2. Distinguish an approved pattern from a justified special case, a legacy
   surface to improve and a deprecated choice to avoid in new work. Confirm
   in the rendered experience. Never replace every table on a text match.
3. Start with the shared interaction and one complete journey. Recheck
   neighboring consumers, including the busiest and the least privileged.
   Preserve old links, navigation, focus and saved preferences.
4. Record outstanding consumers and the deciding evidence in the project's
   existing issue tracker. Keep unrelated work out of urgent fixes.

## Lists and bulk decisions

- Clicking row whitespace opens that record. A link within the row opens its
  own destination. Selecting text, selecting rows, using modifier keys and
  opening a menu must preserve their intended behavior.
- Show which population is selected. Distinguish this page, explicit picks
  across pages and every filtered match. State what will change, what will
  be left out and why. Preserve the active filters on return.
- Test one action at several origins, different actions with one name, a
  change of eligibility after preview, one excluded item and a scope change.
  Never merge permissions, intent or expected revisions to simplify labels.
- Group compatible actions only when their business effects match. Otherwise
  identify the affected records, destination and consequence in visible
  words before the person decides. An internal identifier is rarely useful.
- The accessibility name and the visible label both matter. Inspect icon-only
  controls for meaningful context. Mark unrelated action regions separately.

## Remove generic design choices

Identify what only this product's user needs to see together. Try removing
the product name. If the screen could still represent any dashboard, check
whether summary cards, badges, gradients or nested panels have displaced
the work. Keep information density suited to the task. Use visual emphasis
to express priority and position. Review the surrounding journey, including
older screens, with real content shapes and permitted data.
