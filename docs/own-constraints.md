# Own constraints

Some things that matter for a cable route are in no open dataset (see ADR-0030, data group C). A
planner draws them as polygons in `core.user_constraint`; the cost surface reads the constraints
in force from `core.user_constraint_current`.

| Column | Meaning |
|---|---|
| `effect` | `barrier`: a route may not enter. `avoid`: the cost inside is multiplied by `factor` (above 1). `prefer`: the cost inside is multiplied by `factor` (below 1). |
| `factor` | Empty for a barrier; above 1 for avoid; below 1 for prefer; at most 1000. |
| `reason` | Why, in one sentence: "gas pipeline DN 300, operator letter of 2026-11-30". |
| `author` | Who drew it. |
| `geom` | The area in EPSG:25832. Draw a line feature (a pipeline) as a narrow polygon with its safety strip. |

## Drawing in QGIS
1. Add a PostgreSQL connection to the database of the environment with the application role
   (`cabler_app`; host, port, database and password from `env/<environment>.env`).
2. Add the layer `core.user_constraint` and switch on editing. QGIS uses `constraint_id` as the key.
3. Draw the polygon and fill `effect`, `factor`, `reason` and `author`. Leave `constraint_id`
   and `created_at` to the database, and the three `retired_*` columns empty.
4. Save. The database refuses a row that breaks a rule (a barrier with a factor, an avoid below 1,
   an empty reason, an invalid geometry), and QGIS shows its message.

## Changing a constraint
A constraint is never changed or deleted; a route computed with it must stay explainable.

- **No longer true:** fill `retired_by` and `retire_reason` and save. The database sets
  `retired_at`. A retired constraint cannot be retired again.
- **Wrong shape or factor:** retire it as above and draw a new one.

Changing any other column, or deleting a row, is refused, for the application role by its
privileges and for every role by a trigger.
