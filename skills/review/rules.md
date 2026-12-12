# Review rules

Keep rule IDs stable across revisions. Each rule starts with its ID and a space.

COMMON-01 Check whether changed control flow returns wrong results on boundary or empty inputs.
COMMON-02 Check whether failures leak resources, corrupt state or leave partial writes.
COMMON-03 Check for conflicting concurrent access to shared mutable state.
LANG-01 In C++ check object lifetimes and ownership. In Python check mutable defaults and exception paths.
PROJECT-01 Check behavior against explicit repository contracts visible in the diff, including compatibility of configuration keys.
