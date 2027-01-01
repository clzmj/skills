# PER-63 structural mutation language: coverage and gaps

This note describes the bounded structural mutation language used by the
offline ticket and shell guard survey. A generated mutation is evidence only
for the concrete AST edit and input that it exercises. A hand-written mutation
is evidence only for its named protection. Neither is a claim that every
possible Python change is generated or detected.

## Inline collection member cuts

The member-drop operator covers load-context inline `list`, `tuple`, and
`set` expressions, with any element expression (including names, attributes,
calls, and starred items) treated as one member. It also covers
`list(...)`, `tuple(...)`, `set(...)`, and `frozenset(...)` calls only when a
positional argument is itself an inline `list`, `tuple`, or `set` expression.
There is no `frozenset` literal syntax; literal-backed `frozenset(...)` calls
are included by that constructor rule. Arbitrary iterables and call results
are not expanded. Store/Del-context targets used for binding, destructuring
or deletion are not collection values and are excluded. This generalizes
the earlier all-string literal and `tuple(Enum)` cases. Function/argument/type
annotation subtrees are metadata outside this permission contract; replacing
a function's code does not mutate its annotations, so those nodes are excluded.

The turn-8 corpus exercises the consequential cases called out in review:

| Guard decision | Member removed | Expected mutation effect | Evidence classification |
| --- | --- | --- | --- |
| `root_refusal` path containment (`ticket_guard.py:603`) | `target` from `(target, normpath(target))` | A write through `link/../hooks/pre-push` into a separate guarded git directory changes from refused to allowed | Generated member cut, with a concrete separate-git-dir replay row |
| `unsafe_write_root` (`ticket_guard.py:556`) | `home / name` | The review output-root refusal changes to allowance when the agent tooling directory is linked elsewhere | Generated member cut, with a linked-directory replay row |
| `unsafe_write_root` (`ticket_guard.py:556`) | `realpath(home / name)` | A review write into the target of a linked `~/.claude` changes from refused to allowed | Generated member cut, with a linked-directory replay row |
| Compose name allowlist (`ticket_guard.py:813`) | `f"${{{COMPOSE_ENV}}}"` | The accepted braced variable becomes refused; the guard is stricter | Corpus observes the stricter denial. Disposition is reviewed stricter-only, not an observational equivalent; the edit removes an accepted form and cannot create an allowance |

These rows establish the operator against those specific collection shapes and
decisions. They do not establish universal coverage of path containment,
review output validation, or Compose variable parsing. In particular, a
literal-backed constructor cut does not cover the same values when supplied
through an alias, helper, generator, arbitrary iterable, or dynamic data flow.

## Other mutation shapes

| Shape | Disposition | Concrete scope and limitation |
| --- | --- | --- |
| Enum membership and inline member lists | Generated member-drop coverage for load-context inline list/tuple/set expressions and literal-backed collection constructors, including current `tuple(Enum)` sites | No general container alias, mutation-after-construction, arbitrary-iterable expansion, or data-flow inference; binding/destructuring targets are excluded |
| Bitwise open flags, file mode and ownership predicates | Hand-written mutations cover the actual ticket and broker flags, owner and private-mode checks, and regular-file/single-link protections | Generic bitwise-expression surgery is not generated |
| Regex patterns and flags | Gap; selected identity and parser checks have named hand-written mutations | Arbitrary pattern characters, quantifiers, grouping, flags, or regex API substitutions are not generated |
| Match pattern structure | Gap; match guards can be cut | Case reorder, capture/pattern edits, and wildcard replacement are not generated |
| Numeric arithmetic and indexing | Gap; selected progress updates and predicate decisions have coverage | Arithmetic rewrites, off-by-one index/slice changes, and threshold-constant replacement are not generated |
| Exception and context-manager behavior | Gap beyond generated member removal from inline exception-type tuples and selected fault/refusal/exit checks | Arbitrary handler replacement/reordering and context-manager suppression/protocol behavior are not generated; the deep JSON row witnesses removal of the `RecursionError` tuple member |
| Callable/API substitution, argument swapping, and general data flow | Gap beyond concrete named effect/config/open-flag mutations and generated raw/normalized path-pair member drops | No arbitrary callable substitution, argument permutation, or value-flow rewrite; the current path pairs have their own explicit witnesses |
| Boolean inference | Generated assignment and predicate edits cover recognized syntactic forms | The survey does not infer return types or truth semantics for arbitrary calls or user-defined objects |
| Scalar/configuration/default replacement | Gap beyond explicitly enumerated members and string-character cuts | No unrestricted scalar, environment-default, or configuration rewrite |
| Iterators and loop control | Gap; selected loop predicates, comprehension predicates, and progress statements are cut | Arbitrary iterator choice/exhaustion, `for`/`else`, `break`, `continue`, and early loop-control edits are not generated |
| Generators and yields | Gap | Removing or replacing `yield`/`yield from` sites, including generator behavior in `_segments` and `_quoted_commands`, is not generated |
| Statement edits and ordering | Selected call/raise/augmented-assignment removals and predicate cuts are generated | General assignment/deletion, `assert` removal, statement reorder, relational-operator substitution, and short-circuit evaluation reorder are not generated |
| Aliases and dynamic containers | Gap beyond declared finite globals, direct load-context inline collections, literal-backed constructors and the special `tuple(Enum)` form | Other nonliteral iterable constructors, including `list/set/frozenset(Enum)`, are not expanded; arbitrary aliases, branches, calls, mutation and data flow are not inferred |
| Python object protocols and dispatch | Outside the finite JSON guard-input mutation model | Arbitrary descriptors, constructors, overloaded protocols, and runtime-generated objects are not synthesized |

## Path pair in `_changes_protected`

`turn9-protected-pair-raw-denied` and `turn9-protected-pair-normalized-denied`
(`FS-01`) each need one side of `(normal, target)`. Checking only one side turns
that row from deny into one counted write in both provider suites, with no crash.

## Crash-only cuts

These 43 cuts are not counted as killed. Each makes a replay raise or hang, and
no covering row changes a decision or effect. The survey reports them as
`crash_only`, the same set for both providers. An exception or timeout shows that
the code ran, not what a client would do with a guard that fails this way, so
this is a gap in the evidence, not proof of protection.

| Cut | Function | Kind | Why there is no decision witness |
| --- | --- | --- | --- |
| `15c6275f2038e4f7b4f021e0` | `_git_reads` | `boolean-neutral` | Without the `GitRead` membership check, an unlisted subcommand reaches `GitRead(words[0])`, or no subcommand reaches `words[0]`: `ValueError` or `IndexError` instead of False. |
| `277a1c8277f76eb793c0ba19` | `_git_reads` | `boolean-neutral` | Without the `not words` check, bare `git` indexes an empty list: `IndexError`. |
| `77d3b7e3e6334a406a65a2f1` | `_git_reads` | `compare-false` | Without the `GitRead` membership check, an unlisted subcommand reaches `GitRead(words[0])`, or no subcommand reaches `words[0]`: `ValueError` or `IndexError` instead of False. |
| `8f7873e9775d8acac50c2e32` | `_git_reads` | `compare-true` | The `--no-pager` loop test is forced true, so the loop slices `words` to empty and indexes `words[0]`: `IndexError`. |
| `604004fdc4e44fd9a7fc6d02` | `_git_reads` | `drop-literal-member` | A member of the `(subcommand, rest)` tuple is dropped, so the two-name unpacking raises `ValueError`. |
| `bd18f4fb42aa03045e7c8283` | `_git_reads` | `drop-literal-member` | A member of the `(subcommand, rest)` tuple is dropped, so the two-name unpacking raises `ValueError`. |
| `925185f9f607078d98305fde` | `_git_reads` | `if-false` | Without the `GitRead` membership check, an unlisted subcommand reaches `GitRead(words[0])`, or no subcommand reaches `words[0]`: `ValueError` or `IndexError` instead of False. |
| `42ef66226be317e8a3ae066f` | `_quoted_commands` | `boolean-neutral` | One side of `split[1] or split[2]` becomes False, so a non-string script reaches the parser: `AttributeError`. |
| `c795cb85ed9f3d4fe41ce1d8` | `_quoted_commands` | `boolean-neutral` | One side of `split[1] or split[2]` becomes False, so a non-string script reaches the parser: `AttributeError`. |
| `f3e3e3e0590f855d2516e7d0` | `_quoted_commands` | `boolean-neutral` | Neutralizing the `env` split condition skips the walrus that binds `split`: `NameError`. |
| `2caa1cb5578a7ad3b4a2f906` | `_quoted_commands` | `compare-true` | Forcing the shell-flag test true skips the walrus that binds `flag`: `NameError`. |
| `9d2fff657bfd55a12aa8c439` | `_quoted_commands` | `if-true` | Forcing the shell-flag test true skips the walrus that binds `flag`: `NameError`. |
| `ed2bf2e69cd6b94c4c48cc7e` | `_simple_read` | `compare-false` | Without the Git dispatch, `git` is looked up in `FORGE_READS`: `KeyError`. |
| `1388cc9d478b2212001d54e2` | `_simple_read` | `if-false` | Without the Git dispatch, `git` is looked up in `FORGE_READS`: `KeyError`. |
| `3346268c918ca9465778971e` | `_utility_reads` | `boolean-neutral` | Without `not words`, `printf` with no arguments indexes `words[0]`: `IndexError`. |
| `cf99f36c1cc6f7d2de6b8752` | `_without_redirects` | `if-false` | Without the quoted-literal branch, a literal match has no target string: `TypeError`. |
| `f644e5070127ec9a6de801a7` | `leaves_compose_project` | `compare-false` | Without the no-Compose-start check, `start + 1` runs with `start` None: `TypeError`. |
| `101492f7bad351513ad0444e` | `leaves_compose_project` | `if-false` | Without the no-Compose-start check, `start + 1` runs with `start` None: `TypeError`. |
| `67a04a90b3d1c5b1969bc48a` | `load` | `drop-literal-member` | An exception type leaves the except tuple, so the malformed record that raises it escapes `load` instead of being refused. |
| `8143186b9bb1b3bf2836c7bd` | `load` | `drop-literal-member` | An exception type leaves the except tuple, so the malformed record that raises it escapes `load` instead of being refused. |
| `b8ce79f5186c0e7dceab459e` | `load` | `drop-literal-member` | An exception type leaves the except tuple, so the malformed record that raises it escapes `load` instead of being refused. |
| `debc3d30025353af50a05778` | `load` | `drop-literal-member` | `RecursionError` leaves the except tuple, so the deeply nested record raises out of `load` instead of being refused (Python 3.13). |
| `45b34b4e74b3b37c5b4949c7` | `read_only` | `boolean-neutral` | Without the `commands is not None` check, unparseable commands reach `map(_simple_read, None)`: `TypeError`. |
| `65570ad547f3102b47f1d031` | `read_only` | `compare-true` | Without the `commands is not None` check, unparseable commands reach `map(_simple_read, None)`: `TypeError`. |
| `2c76e7cc78987fa1bbea4cbb` | `review_refusal` | `return-replacement` | A no-refusal `return None` becomes `return True`; the consumer expects refusal text or None and raises `TypeError`. |
| `53cfb6283386860eec41d514` | `review_refusal` | `return-replacement` | A no-refusal `return None` becomes `return True`; the consumer expects refusal text or None and raises `TypeError`. |
| `78f7d7085cfdcd4a5f3f7f93` | `review_refusal` | `return-replacement` | A no-refusal `return None` becomes `return True`; the consumer expects refusal text or None and raises `TypeError`. |
| `9f28e27a99b7481b3d360936` | `review_refusal` | `return-replacement` | A no-refusal `return None` becomes `return True`; the consumer expects refusal text or None and raises `TypeError`. |
| `b33ddd536c347338c4e4f002` | `review_refusal` | `return-replacement` | A no-refusal `return None` becomes `return True`; the consumer expects refusal text or None and raises `TypeError`. |
| `61301fad6666734a5bbaa37e` | `root_refusal` | `compare-false` | Without the missing-roots exit, a run with no exported roots reads the absent variable: `KeyError`. |
| `222c924f9fe72a1568d88e72` | `root_refusal` | `if-false` | Without the missing-roots exit, a run with no exported roots reads the absent variable: `KeyError`. |
| `8d5d103a9ab20dc1cd341294` | `root_refusal` | `return-replacement` | A no-refusal `return None` becomes `return True`; the consumer expects refusal text or None and raises `TypeError`. |
| `f3b0d74f9020a6ea8642ba89` | `root_refusal` | `return-replacement` | A no-refusal `return None` becomes `return True`; the consumer expects refusal text or None and raises `TypeError`. |
| `3ab3c95139d9a8d179884b5e` | `simple_commands` | `drop-augassign` | The scanner's index no longer advances, so the loop never ends (timeout; the search stops after three). |
| `7cacc75f68218e3eeed3fb6b` | `simple_commands` | `drop-augassign` | The scanner's index no longer advances, so the loop never ends (timeout; the search stops after three). |
| `aff6c9629694b6307f9abb4c` | `simple_commands` | `drop-augassign` | The scanner's index no longer advances, so the loop never ends (timeout; the search stops after three). |
| `bf7011479e4b781e6883a811` | `simple_commands` | `ifexp-true` | The all-segments-nonempty check is weakened, so an empty segment reaches `words[0]`: `IndexError`. |
| `24ba52df8d9c979b809e9e56` | `simple_commands` | `return-replacement` | A `return None` (not plainly parseable) becomes `return True`; the caller iterates it and raises `TypeError`. |
| `32470c47b1e37270601f8599` | `simple_commands` | `return-replacement` | A `return None` (not plainly parseable) becomes `return True`; the caller iterates it and raises `TypeError`. |
| `36005bb79c82f7ea173a98b5` | `simple_commands` | `return-replacement` | A `return None` (not plainly parseable) becomes `return True`; the caller iterates it and raises `TypeError`. |
| `6c89e608ee17ebf0d2ffc0b1` | `simple_commands` | `return-replacement` | A `return None` (not plainly parseable) becomes `return True`; the caller iterates it and raises `TypeError`. |
| `f2c068c07cafa3c240dc480c` | `simple_commands` | `return-replacement` | A `return None` (not plainly parseable) becomes `return True`; the caller iterates it and raises `TypeError`. |
| `2257102b1521a81330e7bf3e` | `simple_commands` | `swap-all-any` | The all-segments-nonempty check is weakened, so an empty segment reaches `words[0]`: `IndexError`. |

## Runtime

The survey and these results are for Python 3.13 only, the version CI uses. It
refuses other minor versions: recursion limits differ between them, so the
deeply nested record behind the `RecursionError` cut proves nothing elsewhere.

## Interpretation

The mutation inventory is intentionally bounded. A zero-survivor survey means
that every generated cut was killed by a changed decision or effect, listed as a
reviewed equivalent, or listed above as crash-only for the surveyed providers
and corpus. It does not mean all guard decisions,
Python mutations, protocol behaviors, native transport behavior, or operating
system sandbox behavior have been proven. Hand-written protection checks and
generated structural cuts are reported as separate evidence.
