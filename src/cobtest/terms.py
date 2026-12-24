"""Formulas over whole numbers.

A run builds tens of thousands of formulas and the solver sees few of them.
Building them with the Z3 bindings took most of the time, so they are plain
Python objects here, turned into Z3 ones only when a question is asked. The
names follow Z3's so that the rest of the code reads the same.
"""

from __future__ import annotations

from itertools import count
from typing import Any
from weakref import WeakValueDictionary

import z3

_serial = count(1)
_interned: WeakValueDictionary[str, "Term"] = WeakValueDictionary()


class Term:
    __slots__ = ("op", "args", "uid", "_names", "__weakref__")

    def __init__(self, op: str, args: tuple[Any, ...]):
        self.op, self.args, self.uid = op, args, next(_serial)
        self._names: frozenset[str] | None = None

    # -- building ------------------------------------------------------

    def __add__(self, other: Any) -> Any:
        return self if type(other) is int and other == 0 else Term("+", (self, other))

    def __radd__(self, other: Any) -> Any:
        return self.__add__(other)

    def __sub__(self, other: Any) -> Any:
        return self if type(other) is int and other == 0 else Term("-", (self, other))

    def __rsub__(self, other: Any) -> Any:
        return Term("-", (other, self))

    def __mul__(self, other: Any) -> Any:
        if type(other) is int:
            if other == 1:
                return self
            if other == 0:
                return 0
        return Term("*", (self, other))

    __rmul__ = __mul__

    def __neg__(self) -> "Term":
        return Term("*", (self, -1))

    def __eq__(self, other: object) -> Any:
        return Term("==", (self, other))

    def __ne__(self, other: object) -> Any:
        return Term("!=", (self, other))

    def __lt__(self, other: Any) -> "Term":
        return Term("<", (self, other))

    def __le__(self, other: Any) -> "Term":
        return Term("<=", (self, other))

    def __gt__(self, other: Any) -> "Term":
        return Term(">", (self, other))

    def __ge__(self, other: Any) -> "Term":
        return Term(">=", (self, other))

    def __hash__(self) -> int:
        return self.uid

    def __bool__(self) -> bool:
        raise TypeError("the truth of a formula is not known")

    # -- looking -------------------------------------------------------

    def num_args(self) -> int:
        return 0 if self.op in ("var", "const") else len(self.args)

    def decl(self) -> "Term":
        return self

    def name(self) -> str:
        return self.args[0] if self.op == "var" else ""

    def get_id(self) -> int:
        return self.uid

    def eq(self, other: Any) -> bool:
        if self is other:
            return True
        if not isinstance(other, Term) or self.op != other.op or len(self.args) != len(other.args):
            return False
        return all(a.eq(b) if isinstance(a, Term) else not isinstance(b, Term) and a == b for a, b in zip(self.args, other.args))

    def names(self) -> frozenset[str]:
        """Variables of the formula."""
        if self._names is None:
            if self.op == "var":
                self._names = frozenset(self.args)
            else:
                parts = [a.names() for a in self.args if isinstance(a, Term)]
                self._names = parts[0] if len(parts) == 1 else frozenset().union(*parts)
        return self._names

    def __repr__(self) -> str:
        return self.name() or f"({self.op} {' '.join(map(repr, self.args))})"


def Int(name: str) -> Term:
    term = _interned.get(name)
    if term is None:
        term = _interned[name] = Term("var", (name,))
    return term


def IntVal(value: int) -> Any:
    return value


def BoolVal(value: bool) -> Term:
    return Term("const", (value,))


def _many(op: str, items: tuple[Any, ...]) -> Term:
    if len(items) == 1 and isinstance(items[0], (list, tuple)):
        items = tuple(items[0])
    return Term(op, tuple(BoolVal(x) if isinstance(x, bool) else x for x in items))


def And(*items: Any) -> Term:
    return _many("and", items)


def Or(*items: Any) -> Term:
    return _many("or", items)


def Not(x: Any) -> Term:
    if isinstance(x, bool):
        return BoolVal(not x)
    return x.args[0] if x.op == "not" else Term("not", (x,))


def If(condition: Any, yes: Any, no: Any) -> Any:
    if isinstance(condition, bool):
        return yes if condition else no
    return Term("if", (condition, yes, no))


def Sum(*items: Any) -> Any:
    if len(items) == 1 and isinstance(items[0], (list, tuple)):
        items = tuple(items[0])
    constant = sum(x for x in items if isinstance(x, int))
    terms = tuple(x for x in items if not isinstance(x, int))
    if not terms:
        return constant
    if constant:
        terms = (*terms, constant)
    return terms[0] if len(terms) == 1 else Term("sum", terms)


def to_z3(term: Any, memo: dict[int, Any]) -> Any:
    """The Z3 formula of a term; ``memo`` is shared by the formulas of a run."""
    if not isinstance(term, Term):
        return z3.IntVal(term)
    got = memo.get(term.uid)
    if got is not None:
        return got
    op = term.op
    if op == "var":
        out = z3.Int(term.args[0])
    elif op == "const":
        out = z3.BoolVal(term.args[0])
    else:
        a = [to_z3(x, memo) for x in term.args]
        if op == "+":
            out = a[0] + a[1]
        elif op == "-":
            out = a[0] - a[1]
        elif op == "*":
            out = a[0] * a[1]
        elif op == "==":
            out = a[0] == a[1]
        elif op == "!=":
            out = a[0] != a[1]
        elif op == "<":
            out = a[0] < a[1]
        elif op == "<=":
            out = a[0] <= a[1]
        elif op == ">":
            out = a[0] > a[1]
        elif op == ">=":
            out = a[0] >= a[1]
        elif op == "and":
            out = z3.And(a)
        elif op == "or":
            out = z3.Or(a)
        elif op == "not":
            out = z3.Not(a[0])
        elif op == "if":
            out = z3.If(a[0], a[1], a[2])
        else:
            out = z3.Sum(a)
    memo[term.uid] = out
    return out
