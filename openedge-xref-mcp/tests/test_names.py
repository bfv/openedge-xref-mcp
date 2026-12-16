from pathlib import Path

import pytest

from openedge_xref_mcp.indexer import XrefIndex
from openedge_xref_mcp.names import (
    MAX_CANDIDATES,
    MAX_SUGGESTIONS,
    AmbiguousNameError,
    UnknownNameError,
)


def _write(root: Path, program: str, *lines: str) -> Path:
    path = root / (program.strip("./\\").replace("/", "_").replace("\\", "_").replace(":", "_"))
    path = path.with_name(f"{path.name}.xref")
    rows = [f"1 COMPILE {program.removeprefix('./src/')}", *lines]
    path.write_text("".join(f"{program} {program} {row}\n" for row in rows))
    return path


def _targets(index: XrefIndex, name: str) -> list[str]:
    return index.resolve_target(name).targets


# ----------------------------------------------------------------------- programs


@pytest.mark.parametrize(
    "name",
    [
        "./src/app/service/OrderService.cls",
        "./SRC/App/service/orderservice.cls",
        ".\\src\\app\\service\\OrderService.cls",
        "src/app/service/OrderService.cls",
        "app/service/OrderService.cls",
        "./app/service/OrderService.cls",
        "app\\service\\ORDERSERVICE.CLS",
        "OrderService.cls",
        "app.service.OrderService",
        "service.orderservice",
        "OrderService",
        " OrderService ",
    ],
)
def test_ways_to_name_a_class(tmp_path: Path, name: str):
    _write(tmp_path, "./src/app/service/OrderService.cls")
    _write(tmp_path, "./src/app/service/OrderService_UT.cls")
    index = XrefIndex.build(tmp_path)

    assert index.resolve_program(name) == "./src/app/service/OrderService.cls"


@pytest.mark.parametrize(
    ("name", "program"),
    [
        ("order.p", "C:\\dev\\src/app\\order.p"),
        ("app/Order.p", "C:\\dev\\src/app\\order.p"),
        ("c:/dev/src/app/order.p", "C:\\dev\\src/app\\order.p"),
        ("SRC\\app\\main.W", "C:\\dev\\src/app\\main.w"),
    ],
)
def test_procedures_with_an_absolute_path(tmp_path: Path, name: str, program: str):
    _write(tmp_path, "C:\\dev\\src/app\\order.p")
    _write(tmp_path, "C:\\dev\\src/app\\main.w")
    index = XrefIndex.build(tmp_path)

    assert index.resolve_program(name) == program


@pytest.mark.parametrize("name", ["Service.cls", "Service", "vice/OrderService.cls", "p", "", "./"])
def test_only_whole_segments_match(tmp_path: Path, name: str):
    _write(tmp_path, "./src/app/service/OrderService.cls")
    _write(tmp_path, "./src/app/order.p", "2 RUN x.p", "3 NEW app.service.OrderService")
    index = XrefIndex.build(tmp_path)

    with pytest.raises(UnknownNameError):
        index.resolve_program(name)
    with pytest.raises(UnknownNameError):
        index.resolve_target(name)


def test_ambiguous_program_lists_the_candidates(tmp_path: Path):
    _write(tmp_path, "./src/app/Order.cls")
    _write(tmp_path, "./src/web/Order.cls")
    index = XrefIndex.build(tmp_path)

    for name in ("Order", "order.cls"):
        with pytest.raises(AmbiguousNameError) as error:
            index.resolve_program(name)
        assert error.value.candidates == ["./src/app/Order.cls", "./src/web/Order.cls"]
        assert "./src/web/Order.cls" in str(error.value)
    assert index.resolve_program("web.Order") == "./src/web/Order.cls"


def test_number_of_listed_candidates_is_bounded(tmp_path: Path):
    for number in range(MAX_CANDIDATES + 3):
        _write(tmp_path, f"./src/m{number:02}/order.p")
    index = XrefIndex.build(tmp_path)

    with pytest.raises(AmbiguousNameError, match=r"fits 23 programs(?s:.*)and 3 more") as error:
        index.resolve_program("order.p")
    assert str(error.value).count("order.p\n") == MAX_CANDIDATES


def test_exact_program_name_wins(tmp_path: Path):
    _write(tmp_path, "./order.p")
    _write(tmp_path, "./src/order.p")
    index = XrefIndex.build(tmp_path)

    assert index.resolve_program("./order.p") == "./order.p"
    assert index.resolve_program(".\\ORDER.P") == "./order.p"
    # without "./" it is the end of both names
    with pytest.raises(AmbiguousNameError):
        index.resolve_program("order.p")


def test_program_suggestions(tmp_path: Path):
    for number in range(10):
        _write(tmp_path, f"./src/m{number}/OrderService.cls")
    _write(tmp_path, "./src/app/invoice.p")
    index = XrefIndex.build(tmp_path)

    with pytest.raises(UnknownNameError) as error:
        index.resolve_program("m7.OrderServise")
    assert len(error.value.suggestions) == MAX_SUGGESTIONS
    # the same file in another directory, best match first
    with pytest.raises(UnknownNameError) as error:
        index.resolve_program("/home/me/m7/OrderService.cls")
    assert error.value.suggestions[0] == "./src/m7/OrderService.cls"
    with pytest.raises(UnknownNameError) as error:
        index.resolve_program("invoice")  # not a class
    assert error.value.suggestions == ["./src/app/invoice.p"]
    with pytest.raises(UnknownNameError, match="no similar names") as error:
        index.resolve_program("qqqqqq")
    assert error.value.suggestions == []


def test_empty_index_is_mentioned(tmp_path: Path):
    index = XrefIndex.build(tmp_path)

    with pytest.raises(UnknownNameError, match="index is empty"):
        index.resolve_program("a.p")
    with pytest.raises(UnknownNameError, match="index is empty"):
        index.resolve_target("a.p")


# ------------------------------------------------------------------- call targets


@pytest.fixture
def factory_index(tmp_path: Path) -> XrefIndex:
    _write(tmp_path, "./src/core/Factory.cls", "9 METHOD PUBLIC,,,,,GetInstance,void,")
    _write(
        tmp_path,
        "./src/a.p",
        "2 NEW core.Factory",
        "3 INVOKE core.Factory:GetInstance,INPUT character",
        "4 INVOKE core.IFactory:GetInstance",
        "5 NEW core.FactoryHelper",
        "6 INVOKE core.Factory:Factory",
    )
    return XrefIndex.build(tmp_path)


@pytest.mark.parametrize(
    "name",
    ["core.Factory", "CORE.FACTORY", "Factory", "core/Factory.cls", ".\\src\\core\\Factory.cls"],
)
def test_class_includes_calls_to_its_members(factory_index: XrefIndex, name: str):
    match = factory_index.resolve_target(name)

    assert match.targets == ["core.Factory", "core.Factory:Factory", "core.Factory:GetInstance"]
    assert match.note is None
    assert [s.line_number for s in factory_index.find_call_sites(*match.targets)] == [2, 3, 6]


def test_bare_and_partly_qualified_methods(factory_index: XrefIndex):
    both = ["core.Factory:GetInstance", "core.IFactory:GetInstance"]
    assert _targets(factory_index, "getinstance") == both
    assert _targets(factory_index, "Factory:GetInstance") == both[:1]
    assert _targets(factory_index, "core/Factory.cls:getInstance") == both[:1]


def test_exact_target_wins_and_the_others_are_mentioned(tmp_path: Path):
    _write(tmp_path, "./a.p", "2 RUN save", "3 INVOKE app.Order:Save", "4 RUN b.p", "5 RUN x/b.p")
    index = XrefIndex.build(tmp_path)

    match = index.resolve_target("SAVE")
    assert match.targets == ["save"]
    assert match.note is not None and "app.Order:Save" in match.note
    match = index.resolve_target("b.p")
    assert match.targets == ["b.p"]
    assert match.note is not None and "x/b.p" in match.note


def test_run_targets_with_more_or_less_of_the_path(tmp_path: Path):
    _write(tmp_path, "./src/app/b.p")
    _write(tmp_path, "./a.p", "2 RUN app\\b.p PERSISTENT", "3 RUN b.p", "4 RUN bb.p")
    index = XrefIndex.build(tmp_path)

    assert _targets(index, "app/B.p") == ["app\\b.p"]
    # both can only mean this program
    assert _targets(index, "./src/app/b.p") == ["app\\b.p", "b.p"]

    # now RUN b.p may as well mean the other one
    _write(tmp_path, "./src/web/b.p")
    index.refresh()
    match = index.resolve_target("./src/app/b.p")
    assert match.targets == ["app\\b.p"]
    assert match.note is not None and "b.p" in match.note
    match = index.resolve_target("web/b.p")
    assert match.targets == []
    assert match.note is not None
    assert "known program" in match.note
    assert "possibly also meant: b.p" in match.note


def test_known_names_that_are_never_called(tmp_path: Path):
    _write(
        tmp_path,
        "./src/app/Order.cls",
        "2 METHOD PUBLIC,,,,,Save,void,INPUT x CHARACTER",
        "3 CONSTRUCTOR PUBLIC,,,,Order,void,",
    )
    _write(
        tmp_path,
        "./src/lib.p",
        "2 PROCEDURE cleanUp,,",
        "3 FUNCTION isEmpty,LOGICAL,INPUT x CHARACTER",
        "4 INVOKE app.IOrder:Save",
    )
    index = XrefIndex.build(tmp_path)

    for name, expected in {
        "app.Order": "known program or class (./src/app/Order.cls)",
        "./src/lib.p": "known program",
        "lib.p": "known program",
        "cleanup": "declared as PROCEDURE in ./src/lib.p",
        "isEmpty": "user-defined functions",
        "app.Order:Save": "app.IOrder:Save",  # called through the interface
    }.items():
        match = index.resolve_target(name)
        assert match.targets == []
        assert match.note is not None and expected in match.note

    with pytest.raises(UnknownNameError, match=r"Order\.cls is indexed, but declares no method"):
        index.resolve_target("app.Order:Delete")


def test_target_suggestions(factory_index: XrefIndex):
    with pytest.raises(UnknownNameError) as error:
        factory_index.resolve_target("core.Factry")
    assert "core.Factory" in error.value.suggestions
    with pytest.raises(UnknownNameError) as error:
        factory_index.resolve_target("GetInstanse")
    assert error.value.suggestions[:2] == ["GetInstance", "core.Factory:GetInstance"]
    assert len(error.value.suggestions) <= MAX_SUGGESTIONS
    with pytest.raises(UnknownNameError) as error:
        factory_index.resolve_target("IFactry")  # only its members are called
    assert "core.IFactory" in error.value.suggestions


def test_dynamic_calls_stay_excluded(tmp_path: Path):
    _write(tmp_path, "./a.p", '2 RUN "VALUE(lcProgram) ("')
    index = XrefIndex.build(tmp_path)

    match = index.resolve_target("value(lcProgram)")
    assert match.targets == []
    assert match.note is not None and "dynamic" in match.note
    with pytest.raises(UnknownNameError):
        index.resolve_target("lcProgram")


def test_names_follow_changed_and_removed_files(tmp_path: Path):
    order = _write(tmp_path, "./src/app/Order.cls", "2 METHOD PUBLIC,,,,,Save,void,")
    other = _write(tmp_path, "./src/web/Order.cls")
    caller = _write(tmp_path, "./a.p", "2 INVOKE app.Order:Load")
    index = XrefIndex.build(tmp_path)
    with pytest.raises(AmbiguousNameError):
        index.resolve_program("Order")
    assert _targets(index, "Load") == ["app.Order:Load"]
    assert _targets(index, "Save") == []

    other.unlink()
    _write(tmp_path, "./src/app/Order.cls", "2 METHOD PUBLIC,,,,,Store,void,INPUT x CHARACTER")
    _write(tmp_path, "./a.p", "2 INVOKE app.Order:Delete,INPUT x")
    index.refresh_paths([order, other, caller])

    assert index.resolve_program("Order") == "./src/app/Order.cls"
    assert _targets(index, "Delete") == ["app.Order:Delete"]
    assert _targets(index, "Store") == []
    for gone in ("Load", "Save"):
        with pytest.raises(UnknownNameError):
            index.resolve_target(gone)

    caller.unlink()
    index.refresh()
    match = index.resolve_target("app.Order")
    assert match.targets == []
    assert match.note is not None and "known program" in match.note

    order.unlink()
    index.refresh()
    with pytest.raises(UnknownNameError):
        index.resolve_target("app.Order")


def _type_hierarchy(root: Path) -> XrefIndex:
    _write(root, "./src/core/IFactory.cls", "1 INTERFACE core.IFactory,,,,")
    _write(root, "./src/core/Base.cls", "1 CLASS core.Base,,IMPLEMENTS core.IFactory core.IX,,,,")
    _write(root, "./src/core/Factory.cls", "1 CLASS core.Factory,INHERITS core.Base,,,,,")
    _write(root, "./src/core/Other.cls", "1 CLASS core.Other,,IMPLEMENTS core.IFactory,,,,")
    _write(
        root,
        "./src/main.p",
        "1 NEW core.Factory",
        "2 INVOKE core.Factory:Get,INPUT character",
        "3 INVOKE core.IFactory:Get,INPUT character",
        "4 INVOKE core.Other:Get",
        "5 INVOKE core.Unrelated:Get",
        "6 INVOKE core.IFactory:Reset",
    )
    return XrefIndex.build(root)


def test_note_names_calls_through_related_types(tmp_path: Path):
    index = _type_hierarchy(tmp_path)

    # the interface is implemented by the base class, so it is found indirectly
    match = index.resolve_target("core.Factory:Get")
    assert match.targets == ["core.Factory:Get"]
    assert match.note is not None and match.note.endswith("recorded as core.IFactory:Get.")

    # and the other way around, for every implementation
    match = index.resolve_target("core.IFactory:Get")
    assert match.targets == ["core.IFactory:Get"]
    assert match.note is not None
    assert match.note.endswith("recorded as core.Factory:Get, core.Other:Get.")

    # a class as a whole: everything called on its supertypes
    for name in ("core.Factory", "Factory"):
        match = index.resolve_target(name)
        assert match.targets == ["core.Factory", "core.Factory:Get"]
        assert match.note is not None
        assert match.note.endswith("recorded as core.IFactory:Get, core.IFactory:Reset.")

    # nothing is left out here
    assert index.resolve_target("Get").note is None
    assert index.resolve_target("core.Unrelated:Get").note is None


def test_uncalled_class_mentions_calls_through_its_interface(tmp_path: Path):
    match = _type_hierarchy(tmp_path).resolve_target("Base")
    assert match.targets == []
    assert match.note is not None and "known program" in match.note
    assert "recorded as core.IFactory:Get, core.IFactory:Reset." in match.note


def test_related_types_follow_a_changed_file(tmp_path: Path):
    index = _type_hierarchy(tmp_path)
    _write(tmp_path, "./src/core/Base.cls", "1 CLASS core.Base,,,,,,")
    index.refresh()
    assert index.resolve_target("core.Factory:Get").note is None


def test_circular_inheritance_does_not_hang(tmp_path: Path):
    _write(tmp_path, "./a.cls", "1 CLASS a,INHERITS b,,,,,", "2 INVOKE a:Run")
    _write(tmp_path, "./b.cls", "1 CLASS b,INHERITS a,,,,,", "2 INVOKE b:Run")
    match = XrefIndex.build(tmp_path).resolve_target("a:Run")
    assert match.note is not None and "b:Run" in match.note
