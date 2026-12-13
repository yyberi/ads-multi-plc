"""ADS symbol discovery and expansion of TwinCAT arrays and structures."""

from __future__ import annotations

import ctypes
import logging
import re
from dataclasses import dataclass
from itertools import product
from math import prod
from struct import Struct

import pyads
from pyads.constants import ADSIGRP_SYM_UPLOADINFO2
from pyads.utils import decode_ads

from .ads_connection import ADS_TYPES

_LOGGER = logging.getLogger(__name__)
_DATATYPE_UPLOAD = 0xF00E  # ADSIGRP_SYM_DT_UPLOAD
_UPLOAD_INFO = Struct("<4I")
_TYPE_HEADER = Struct("<8I5H")
_ARRAY_BOUNDS = Struct("<iI")
_ARRAY = re.compile(r"ARRAY\s*\[([^]]+)\]\s+OF\s+(.+)", re.IGNORECASE)
_RANGE = re.compile(r"\s*(-?\d+)\s*\.\.\s*(-?\d+)\s*")
_STRING = re.compile(r"STRING\(\d+\)")
_MAX_TYPE_BYTES = 16 * 1024 * 1024
_MAX_DEPTH = 24
_MAX_ARRAY_ELEMENTS = 1024
_MAX_BOUND_LENGTH = 11  # Signed 32-bit array bounds, including the sign.
_MAX_EXPANDED_SYMBOLS = 30000
MAX_PREVIEW_SYMBOLS = 12


@dataclass(frozen=True, slots=True)
class PlcSymbol:
    """A full ADS path and its declared PLC type."""

    name: str
    type: str
    base_type: str | None = None

    @property
    def supported_type(self) -> str | None:
        """Return a type the integration can read and store."""
        declared = (self.base_type or self.type).upper()
        if _STRING.fullmatch(declared):
            return "STRING"
        return declared if declared in ADS_TYPES else None


def index_symbols(symbols: dict[str, PlcSymbol]) -> dict[str, PlcSymbol]:
    """Match manually entered PLC paths independently of letter case."""
    return {symbol.name.casefold(): symbol for symbol in symbols.values()}


@dataclass(frozen=True, slots=True)
class SymbolCatalog:
    """Symbols from an ADS endpoint and the result of type expansion."""

    symbols: dict[str, PlcSymbol]
    limited: bool = False


@dataclass(frozen=True, slots=True)
class _DataType:
    name: str
    type: str
    dimensions: tuple[tuple[int, int], ...]
    children: tuple[_DataType, ...]


def _read_type_entry(
    payload: bytes, start: int, limit: int, depth: int = 0
) -> tuple[_DataType, int]:
    if depth >= _MAX_DEPTH or start + _TYPE_HEADER.size > limit:
        msg = "Truncated ADS data type entry"
        raise ValueError(msg)

    size, version, *_, name_size, type_size, comment_size, dims, children = (
        _TYPE_HEADER.unpack_from(payload, start)
    )
    end = start + size
    name_start = start + _TYPE_HEADER.size
    type_start = name_start + name_size + 1
    bounds_start = type_start + type_size + 1 + comment_size + 1
    offset = bounds_start + dims * _ARRAY_BOUNDS.size
    if version != 1 or not offset <= end <= limit:
        msg = "Invalid ADS data type entry"
        raise ValueError(msg)

    bounds = tuple(
        _ARRAY_BOUNDS.unpack_from(payload, bounds_start + index * _ARRAY_BOUNDS.size)
        for index in range(dims)
    )
    fields = []
    for _index in range(children):
        field, offset = _read_type_entry(payload, offset, end, depth + 1)
        fields.append(field)
    return (
        _DataType(
            decode_ads(payload[name_start : name_start + name_size]),
            decode_ads(payload[type_start : type_start + type_size]),
            bounds,
            tuple(fields),
        ),
        end,
    )


def _read_data_types(plc: pyads.Connection) -> dict[str, _DataType]:
    info = plc.read(
        ADSIGRP_SYM_UPLOADINFO2,
        0,
        ctypes.c_ubyte * 24,
        return_ctypes=True,
        check_length=False,
    )
    if info is None:
        return {}
    _, _, count, size = _UPLOAD_INFO.unpack_from(bytes(info))
    if not count or not size:
        return {}
    if size > _MAX_TYPE_BYTES:
        msg = "ADS data type table is too large to expand"
        raise ValueError(msg)
    raw = plc.read(_DATATYPE_UPLOAD, 0, ctypes.c_ubyte * size, return_ctypes=True)
    payload = bytes(raw)
    types = {}
    offset = 0
    for _index in range(count):
        entry, offset = _read_type_entry(payload, offset, len(payload))
        types[entry.name.upper()] = entry
    return types


def _array_type(type_name: str) -> tuple[str, tuple[tuple[int, int], ...]]:
    match = _ARRAY.fullmatch(type_name)
    if match is None:
        return type_name, ()
    ranges = []
    for dimension in match[1].split(","):
        bounds = _RANGE.fullmatch(dimension)
        if bounds is None or any(
            len(value) > _MAX_BOUND_LENGTH for value in bounds.groups()
        ):
            return type_name, ()
        low, high = map(int, bounds.groups())
        if high < low:
            return type_name, ()
        ranges.append((low, high - low + 1))
    return match[2], tuple(ranges)


def _expand_symbols(
    symbols: dict[str, PlcSymbol], types: dict[str, _DataType]
) -> SymbolCatalog:
    """Keep uploaded paths authoritative and add missing descendants from types."""
    catalog = dict(symbols)
    limited = False
    maximum = len(symbols) + _MAX_EXPANDED_SYMBOLS

    def add_child(
        path: str, declaration: str, field: _DataType | None, depth: int
    ) -> None:
        # Use inline field metadata only when it matches the uploaded declaration.
        symbol = catalog.setdefault(path, PlcSymbol(path, declaration))
        if symbol.type.upper() == declaration.upper():
            visit(path, declaration, field, depth)

    def visit(path: str, declaration: str, field: _DataType | None, depth: int) -> None:
        nonlocal limited
        if depth >= _MAX_DEPTH or len(catalog) >= maximum:
            limited = True
            return

        element_type, dimensions = _array_type(declaration)
        definition = types.get(declaration.upper())
        details = (
            field if field and (field.dimensions or field.children) else definition
        )
        if details and details.dimensions and not dimensions:
            dimensions = details.dimensions
            element_type = details.type or declaration
        if dimensions:
            if prod(count for _, count in dimensions) > _MAX_ARRAY_ELEMENTS:
                limited = True
                return
            inline_struct = (
                _DataType("", "", (), details.children)
                if details and details.children
                else None
            )
            for indices in product(
                *(range(low, low + count) for low, count in dimensions)
            ):
                index = ",".join(map(str, indices))
                child = f"{path}[{index}]"
                if len(catalog) >= maximum:
                    limited = True
                    break
                add_child(child, element_type, inline_struct, depth + 1)
            return

        if definition and definition.type and not definition.children:
            # TwinCAT can report a native scalar's storage type (e.g. BOOL as BYTE).
            # Only resolve aliases when the declared type is not already supported.
            if (
                catalog[path].supported_type
                or definition.type.upper() == declaration.upper()
            ):
                return
            resolved = PlcSymbol(path, catalog[path].type, base_type=definition.type)
            if resolved.supported_type:
                catalog[path] = resolved
            else:
                visit(path, definition.type, field, depth + 1)
            return

        fields = (
            details.children
            if details and details.children
            else definition.children
            if definition
            else ()
        )
        for member in fields:
            if len(catalog) >= maximum:
                limited = True
                break
            child = f"{path}.{member.name}"
            add_child(child, member.type, member, depth + 1)

    for symbol in symbols.values():
        if not symbol.supported_type:
            visit(symbol.name, symbol.type, None, 0)
    return SymbolCatalog(catalog, limited)


def read_symbol_catalog(plc: pyads.Connection) -> SymbolCatalog:
    """Read published symbols and expand types when the endpoint exposes them."""
    symbols = {}
    for item in plc.get_all_symbols():
        declared_type = item.symbol_type
        if item.name and isinstance(declared_type, str) and declared_type:
            symbols[item.name] = PlcSymbol(item.name, declared_type)
    if all(symbol.supported_type for symbol in symbols.values()):
        return SymbolCatalog(symbols)
    try:
        types = _read_data_types(plc)
    except (pyads.ADSError, ValueError, RuntimeError) as err:
        _LOGGER.debug("ADS data type table unavailable: %s", err)
        types = {}
    return _expand_symbols(symbols, types)
