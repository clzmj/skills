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

## Interpretation

The mutation inventory is intentionally bounded. A zero-survivor survey means
that every generated cut was killed or listed as a reviewed equivalent for
the surveyed providers and corpus. It does not mean all guard decisions,
Python mutations, protocol behaviors, native transport behavior, or operating
system sandbox behavior have been proven. Hand-written protection checks and
generated structural cuts are reported as separate evidence.
