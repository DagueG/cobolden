"""Formulas over whole numbers.

A run builds tens of thousands of formulas and the solver sees few of them.
Building them with the Z3 bindings took most of the time, so they are plain
Python objects here, turned into Z3 ones only when a question is asked. The
names follow Z3's so that the rest of the code reads the same.
"""

from __future__ import annotations

from hashlib import blake2b
from itertools import count
from typing import Any
from weakref import WeakValueDictionary

import z3

_serial = count(1)
_interned: WeakValueDictionary[str, Term] = WeakValueDictionary()


class Term:
    __slots__ = ("__weakref__", "_digest", "_names", "args", "op", "uid")

    def __init__(self, op: str, args: tuple[Any, ...]):
        self.op, self.args, self.uid = op, args, next(_serial)
        self._names: frozenset[str] | None = None
        self._digest = ""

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

    def __neg__(self) -> Term:
        return Term("*", (self, -1))

    def __eq__(self, other: object) -> Any:
        return Term("==", (self, other))

    def __ne__(self, other: object) -> Any:
        return Term("!=", (self, other))

    def __lt__(self, other: Any) -> Term:
        return Term("<", (self, other))

    def __le__(self, other: Any) -> Term:
        return Term("<=", (self, other))

    def __gt__(self, other: Any) -> Term:
        return Term(">", (self, other))

    def __ge__(self, other: Any) -> Term:
        return Term(">=", (self, other))

    def __hash__(self) -> int:
        return self.uid

    def __bool__(self) -> bool:
        raise TypeError("the truth of a formula is not known")

    # -- looking -------------------------------------------------------

    def num_args(self) -> int:
        return 0 if self.op in ("var", "const") else len(self.args)

    def decl(self) -> Term:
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

    def digest(self) -> str:
        """The same for two formulas written the same way."""
        if not self._digest:
            parts = (a.digest() if isinstance(a, Term) else str(a) for a in self.args)
            self._digest = blake2b(f"{self.op} {' '.join(parts)}".encode(), digest_size=10).hexdigest()
        return self._digest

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


OPERATORS = {"==": "=", "!=": "distinct", "sum": "+", "if": "ite"}
TRUE_OR_FALSE = frozenset(("==", "!=", "<", "<=", ">", ">=", "and", "or", "not", "const"))
LONG = 300  # characters; a longer formula gets a name, so that it is written once


def digest(x: Any) -> str:
    return x.digest() if isinstance(x, Term) else str(x)


class Script:
    """Formulas as SMT-LIB text. Z3 reads text far faster than Python can
    build its objects one call at a time."""

    def __init__(self) -> None:
        self.memo: dict[int, tuple[str, tuple[int, ...]]] = {}  # term -> text, named formulas inside
        self.named: dict[int, tuple[str, str, tuple[int, ...]]] = {}  # term -> sort, text, named formulas inside

    def text(self, term: Any) -> tuple[str, tuple[int, ...]]:
        if not isinstance(term, Term):
            return (str(term) if term >= 0 else f"(- {-term})"), ()
        got = self.memo.get(term.uid)
        if got is not None:
            return got
        op = term.op
        if op == "var":
            out: tuple[str, tuple[int, ...]] = f"v{term.uid}", ()
        elif op == "const":
            out = "true" if term.args[0] else "false", ()
        elif not term.args:
            out = "true" if op == "and" else "false" if op == "or" else "0", ()
        else:
            parts, inside = [], ()
            for a in term.args:
                piece, deeper = self.text(a)
                parts.append(piece)
                if deeper:
                    inside = tuple({*inside, *deeper}) if inside else deeper
            body = f"({OPERATORS.get(op, op)} {' '.join(parts)})"
            if len(body) > LONG:
                self.named[term.uid] = "Bool" if op in TRUE_OR_FALSE else "Int", body, inside
                body, inside = f"t{term.uid}", (term.uid,)
            out = body, inside
        self.memo[term.uid] = out
        return out

    def definitions(self, roots: set[int]) -> list[str]:
        """The named formulas these ones need, in order."""
        needed, pending = set(roots), list(roots)
        while pending:
            for uid in self.named[pending.pop()][2]:
                if uid not in needed:
                    needed.add(uid)
                    pending.append(uid)
        return [f"(define-fun t{uid} () {self.named[uid][0]} {self.named[uid][1]})" for uid in sorted(needed)]


_ready = False


def patience(milliseconds: int) -> None:
    """How long the solver may think about one question."""
    ask(f"(set-option :timeout {milliseconds})")


def ask(script: str) -> str:
    """Run SMT-LIB commands and return what Z3 prints."""
    global _ready
    context = z3.main_ctx().ref()
    if not _ready:
        z3.Z3_eval_smtlib2_string(context, "(set-option :timeout 1500)(set-option :produce-unsat-cores true)")
        _ready = True
    try:
        return z3.Z3_eval_smtlib2_string(context, script)
    except z3.Z3Exception as x:
        _ready = False
        z3.Z3_eval_smtlib2_string(context, "(reset)")
        raise RuntimeError(f"Z3 refuses the question: {x}") from None
