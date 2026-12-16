import os
from pathlib import Path
from threading import Event

from openedge_xref_mcp.indexer import CallSite, XrefIndex
from openedge_xref_mcp.watcher import XrefWatcher

FIXTURES_DIR = Path(__file__).parent / "fixtures"


def test_build_index_from_directory():
    index = XrefIndex.build(FIXTURES_DIR)
    assert len(index.xref_files) == 1
    assert "./src/app/service/OrderService.cls" in index.programs()


def test_find_table_usage():
    index = XrefIndex.build(FIXTURES_DIR)
    usages = index.find_table_usage("sports2020.Order")
    assert len(usages) == 3  # ACCESS OrderNum, SEARCH OrderNum, ACCESS CustNum

    field_usages = index.find_table_usage("sports2020.Order", "CustNum")
    assert len(field_usages) == 1


def test_find_table_usage_without_database_qualifier():
    index = XrefIndex.build(FIXTURES_DIR)

    usages = index.find_table_usage("Order")

    assert len(usages) == 3


def test_calls_and_callers():
    index = XrefIndex.build(FIXTURES_DIR)
    callees = index.find_callees("./src/app/service/OrderService.cls")
    assert "fwebh.pas.data.ResponseData" in callees
    assert "app.service.OrderService:OrderToJson" in callees

    callers = index.find_callers("fwebh.pas.data.ResponseData")
    assert "./src/app/service/OrderService.cls" in callers


def test_includes():
    index = XrefIndex.build(FIXTURES_DIR)
    includes = index.get_includes("./src/app/service/OrderService.cls")
    assert includes == ["app/service/common.i"]


def test_search():
    index = XrefIndex.build(FIXTURES_DIR)
    results = index.search("OrderNum")
    assert len(results) >= 2


def _write(path: Path, source_name: str, line: str) -> None:
    path.write_text(
        f"{source_name} {source_name} 1 COMPILE {source_name}\n{source_name} {source_name} {line}\n"
    )


def test_refresh_reparses_only_changed_files(tmp_path: Path):
    file_a = tmp_path / "a.xref"
    file_b = tmp_path / "b.xref"
    _write(file_a, "./a.p", "10 ACCESS sports2020.Order OrderNum")
    _write(file_b, "./b.p", "10 ACCESS sports2020.Customer Name")

    index = XrefIndex.build(tmp_path)
    assert index.programs() == ["./a.p", "./b.p"]
    assert len(index.find_table_usage("sports2020.Order")) == 1

    stats = index.refresh()
    assert stats == {"added": 0, "changed": 0, "removed": 0, "unchanged": 2}

    # touch only file_a with a new mtime and different content
    _write(file_a, "./a.p", "11 ACCESS sports2020.Order CustNum")
    new_mtime = file_a.stat().st_mtime + 5
    os.utime(file_a, (new_mtime, new_mtime))

    stats = index.refresh()
    assert stats == {"added": 0, "changed": 1, "removed": 0, "unchanged": 1}
    assert len(index.find_table_usage("sports2020.Order", "CustNum")) == 1
    assert len(index.find_table_usage("sports2020.Order", "OrderNum")) == 0
    # untouched file's data survives
    assert len(index.find_table_usage("sports2020.Customer")) == 1


def test_refresh_removes_deleted_files(tmp_path: Path):
    file_a = tmp_path / "a.xref"
    _write(file_a, "./a.p", "10 ACCESS sports2020.Order OrderNum")

    index = XrefIndex.build(tmp_path)
    assert "./a.p" in index.programs()

    file_a.unlink()
    stats = index.refresh()
    assert stats == {"added": 0, "changed": 0, "removed": 1, "unchanged": 0}
    assert index.programs() == []
    assert index.find_table_usage("sports2020.Order") == []


def test_refresh_adds_new_files(tmp_path: Path):
    index = XrefIndex.build(tmp_path)
    assert index.programs() == []

    file_a = tmp_path / "a.xref"
    _write(file_a, "./a.p", "10 ACCESS sports2020.Order OrderNum")
    stats = index.refresh()
    assert stats == {"added": 1, "changed": 0, "removed": 0, "unchanged": 0}
    assert index.programs() == ["./a.p"]


def test_watcher_refreshes_index_after_xref_file_is_written(tmp_path: Path):
    index = XrefIndex.build(tmp_path)
    refreshed = Event()

    def refresh(paths: set[str] | None) -> None:
        if paths is None:
            index.refresh()
        else:
            index.refresh_paths(paths)
        refreshed.set()

    watcher = XrefWatcher(tmp_path, refresh, debounce_seconds=0.01)
    watcher.start()
    try:
        _write(tmp_path / "saved.xref", "./saved.p", "10 ACCESS sports2020.Order OrderNum")
        assert refreshed.wait(timeout=2)
    finally:
        watcher.stop()

    assert index.programs() == ["./saved.p"]
    assert len(index.find_table_usage("sports2020.Order", "OrderNum")) == 1


def test_refresh_paths_updates_only_given_files(tmp_path: Path):
    file_a = tmp_path / "a.xref"
    file_b = tmp_path / "b.xref"
    _write(file_a, "./a.p", "10 RUN b.p")
    _write(file_b, "./b.p", "10 ACCESS sports2020.Customer Name")
    index = XrefIndex.build(tmp_path)
    assert index.find_callers("B.P") == ["./a.p"]

    _write(file_a, "./a.p", "10 RUN c.p")
    os.utime(file_a, (file_a.stat().st_mtime + 5,) * 2)
    file_b.unlink()
    stats = index.refresh_paths([file_a, file_b, tmp_path / "unrelated.txt"])

    assert stats == {"added": 0, "changed": 1, "removed": 1, "unchanged": 0}
    assert index.find_callers("b.p") == []
    assert index.find_callers("c.p") == ["./a.p"]
    assert index.find_callees("./a.p") == ["c.p"]
    assert index.programs() == ["./a.p"]


def test_refresh_paths_ignores_files_outside_root(tmp_path: Path):
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside.xref"
    _write(outside, "./o.p", "10 ACCESS sports2020.Order OrderNum")
    index = XrefIndex.build(root)

    assert index.refresh_paths([outside])["added"] == 0
    assert index.programs() == []


def test_same_source_in_two_files_survives_removal_of_one(tmp_path: Path):
    (tmp_path / "pct0").mkdir()
    (tmp_path / "pct1").mkdir()
    file_a = tmp_path / "pct0" / "a.xref"
    file_b = tmp_path / "pct1" / "a.xref"
    _write(file_a, "./a.p", "10 RUN x.p")
    _write(file_b, "./a.p", "10 RUN x.p")
    index = XrefIndex.build(tmp_path)

    file_a.unlink()
    index.refresh()

    assert index.find_callees("./a.p") == ["x.p"]
    assert index.find_callers("x.p") == ["./a.p"]
    assert index.entry_count == 2


def test_queries_return_copies(tmp_path: Path):
    _write(tmp_path / "a.xref", "./a.p", "10 RUN x.p")
    index = XrefIndex.build(tmp_path)

    index.find_callers("x.p").clear()
    index.find_callees("./a.p").clear()
    index.get_program_entries("./a.p").clear()

    assert index.find_callers("x.p") == ["./a.p"]
    assert index.find_callees("./a.p") == ["x.p"]
    assert len(index.get_program_entries("./a.p")) == 2


def test_search_matches_detail_and_source_and_respects_limit(tmp_path: Path):
    _write(tmp_path / "a.xref", "./Alpha.p", "10 ACCESS sports2020.Order OrderNum")
    _write(tmp_path / "b.xref", "./b.p", "10 ACCESS sports2020.Order OrderNum")
    index = XrefIndex.build(tmp_path)

    assert {e.source_name for e in index.search("alpha")} == {"./Alpha.p"}
    assert len(index.search("alpha")) == 2  # every entry of a matching source
    assert len(index.search("ordernum")) == 2
    assert len(index.search("ordernum", xref_type="access")) == 2
    assert len(index.search("ordernum", xref_type="UPDATE")) == 0
    assert len(index.search("", limit=3)) == 3
    assert index.search("no such text") == []


def test_watcher_picks_up_rename_to_xref(tmp_path: Path):
    index = XrefIndex.build(tmp_path)
    refreshed = Event()

    def refresh(paths: set[str] | None) -> None:
        index.refresh() if paths is None else index.refresh_paths(paths)
        if index.programs():
            refreshed.set()

    watcher = XrefWatcher(tmp_path, refresh, debounce_seconds=0.01)
    watcher.start()
    try:
        tmp_file = tmp_path / "out.tmp"
        _write(tmp_file, "./renamed.p", "10 ACCESS sports2020.Order OrderNum")
        tmp_file.rename(tmp_path / "out.xref")
        assert refreshed.wait(timeout=2)
    finally:
        watcher.stop()

    assert index.programs() == ["./renamed.p"]


def test_hyphenated_table_is_not_mixed_up_with_its_prefix(tmp_path: Path):
    _write(tmp_path / "a.xref", "./a.p", "10 ACCESS sports2000.Order-Line Line-num")
    _write(tmp_path / "b.xref", "./b.p", "10 ACCESS sports2000.Order Order-num")
    index = XrefIndex.build(tmp_path)

    assert [e.source_name for e in index.find_table_usage("order-line")] == ["./a.p"]
    assert [e.source_name for e in index.find_table_usage("Order-Line", "line-num")] == ["./a.p"]
    assert [e.source_name for e in index.find_table_usage("sports2000.Order")] == ["./b.p"]


def test_index_name_is_not_field_usage(tmp_path: Path):
    _write(tmp_path / "a.xref", "./a.p", "10 SEARCH sports2020.Order OrderNum")
    index = XrefIndex.build(tmp_path)

    assert len(index.find_table_usage("Order")) == 1
    assert index.find_table_usage("Order", "OrderNum") == []


def test_temp_table_member_is_found_by_name_and_by_class(tmp_path: Path):
    _write(tmp_path / "a.xref", "./C.cls", "10 ACCESS DATA-MEMBER pkg.C:tt id TEMPTABLE")
    index = XrefIndex.build(tmp_path)

    assert len(index.find_table_usage("tt", "id")) == 1
    assert len(index.find_table_usage("pkg.C:tt")) == 1
    assert index.find_table_usage("C") == []
    assert index.find_table_usage("pkg.C") == []


def test_implicit_invoke_counts_as_call(tmp_path: Path):
    _write(tmp_path / "a.xref", "./C.cls", "IMPLICIT INVOKE pkg.Base:Base")
    index = XrefIndex.build(tmp_path)

    assert index.find_callers("pkg.Base:Base") == ["./C.cls"]


def test_references_in_nested_includes_belong_to_the_program(tmp_path: Path):
    for name in ("a", "b"):
        (tmp_path / f"{name}.xref").write_text(
            f"./{name}.p ./{name}.p 1 COMPILE {name}.p\n"
            f"./{name}.p ./{name}.p 2 INCLUDE one.i\n"
            f"./{name}.p ./one.i 3 INCLUDE two.i\n"
            "./one.i ./two.i 4 RUN x.p PERSISTENT\n"
            "./one.i ./two.i 5 ACCESS sports2000.Order OrderNum\n"
        )
    index = XrefIndex.build(tmp_path)

    assert index.programs() == ["./a.p", "./b.p"]
    assert len(index.get_program_entries("./a.p")) == 5
    assert index.find_callers("x.p") == ["./a.p", "./b.p"]
    assert index.find_callees("./b.p") == ["x.p"]
    assert index.get_includes("./a.p") == ["one.i", "two.i"]
    assert [e.program for e in index.find_table_usage("Order")] == ["./a.p", "./b.p"]
    # searching finds entries by program as well as by including file
    assert len(index.search("./a.p")) == 5
    assert len(index.search("one.i")) == 6

    (tmp_path / "a.xref").unlink()
    index.refresh()
    assert index.programs() == ["./b.p"]
    assert index.find_callers("x.p") == ["./b.p"]


def test_dynamic_run_is_a_callee_without_callers(tmp_path: Path):
    _write(tmp_path / "a.xref", "./a.p", '10 RUN "VALUE(lcProgram) ("')
    index = XrefIndex.build(tmp_path)

    assert index.find_callees("./a.p") == ["VALUE(lcProgram)"]
    assert index.find_callers("VALUE(lcProgram)") == []

    (tmp_path / "a.xref").unlink()
    index.refresh()
    assert index.programs() == []


def test_call_sites_group_programs_by_location(tmp_path: Path):
    for name in ("b", "a"):
        (tmp_path / f"{name}.xref").write_text(
            f"./{name}.p ./{name}.p 1 COMPILE {name}.p\n"
            f"./{name}.p ./{name}.p 2 INCLUDE mail.i\n"
            f"./{name}.p ./mail.i 7 RUN sendMail\n"
        )
    with (tmp_path / "b.xref").open("a") as fh:
        fh.write("./b.p ./b.p 9 RUN SendMail\n./b.p ./b.p 9 RUN sendMail\n")
    index = XrefIndex.build(tmp_path)

    assert index.find_call_sites("SENDMAIL") == [
        CallSite("./mail.i", 7, "RUN", ["./a.p", "./b.p"], ["SENDMAIL"]),
        CallSite("./b.p", 9, "RUN", ["./b.p"], ["SENDMAIL"]),
    ]
    assert index.find_call_sites("unknown") == []

    (tmp_path / "b.xref").unlink()
    index.refresh()
    assert index.find_call_sites("sendMail") == [
        CallSite("./mail.i", 7, "RUN", ["./a.p"], ["sendMail"])
    ]
