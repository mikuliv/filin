import json
from io import BytesIO

import pytest

from backend.app.studies.zeek import parse


PAIR = {"ts": 1700000000.25, "id.orig_h": "192.0.2.1", "id.resp_h": "2001:db8::8"}
CONN = {**PAIR, "uid": "C01", "proto": "tcp", "orig_bytes": 0}


def line(**fields):
    return json.dumps(fields, ensure_ascii=False).encode()


def test_jsonl_tracks_physical_and_record_offsets_through_damage():
    first = line(**CONN, note="узел", unknown={"nested": [1, None]})
    last = line(**PAIR, method="GET", uri="/page", status_code=204)
    prefix = b"\n" + first + b"\r\n \n{bad}\r\n"
    conn, error, http = parse(BytesIO(prefix + last))
    assert (conn.kind, conn.format, conn.line, conn.offset, conn.byte_offset) == ("conn", "JSONL", 2, 0, 1)
    assert conn.raw.encode() == first
    assert conn.fields == json.loads(first)
    assert (error.line, error.offset, error.kind, error.raw, error.fields) == (4, 1, "", "", None)
    assert error.error and "{bad}" not in error.error
    assert (http.kind, http.line, http.offset, http.byte_offset) == ("http", 5, 2, len(prefix))
    assert http.raw.encode() == last
    assert "response_body_len" not in http.fields


@pytest.mark.parametrize("code", [0, "0", "NOERROR"])
def test_dns_code_is_not_replaced_or_lost(code):
    record, = parse(BytesIO(line(**PAIR, query="example.test", rcode=code)))
    assert record.kind == "dns"
    assert record.fields["rcode"] == code


def test_source_identification_uses_content():
    minimal = line(**PAIR, proto="udp")
    unknown, = parse(BytesIO(minimal))
    assert unknown.error
    justified, = parse(BytesIO(line(**PAIR, proto="udp", conn_state="S0")))
    assert justified.kind == "conn"
    dns, bad, foreign = parse(BytesIO(b"\n".join([
        line(**PAIR, proto="udp", query="example.test"),
        line(**PAIR, method="GET", query="example.test"),
        line(**CONN, _path="ssl"),
    ])))
    assert dns.kind == "dns"
    assert bad.error and foreign.error


def test_overlong_line_is_drained_with_bounded_reads_before_resume():
    exact = line(**CONN)

    class Pipe(BytesIO):
        def readline(self, size=-1):
            assert 0 < size <= len(exact) + 2
            return super().readline(size)

    prefix = exact + b"\r\n"
    invalid = b"x" * 10000 + b"\n"
    stream = Pipe(prefix + invalid + exact)
    rows = parse(stream, max_record_bytes=len(exact))
    assert next(rows).fields == CONN
    assert stream.tell() == len(prefix)
    error, good = rows
    assert error.error and not error.raw and error.offset == 1
    assert good.fields == CONN
    assert (good.line, good.offset, good.byte_offset) == (3, 2, len(prefix + invalid))


@pytest.mark.parametrize("bad", [
    {"ts": "1"}, {"ts": None}, {"ts": True}, {"ts": 10**400}, {"ts": 1e15},
    {"ts": 253402300799}, {"orig_bytes": 2**64}, {"uid": 12}, {"uid": False},
    {"id.orig_h": "not-an-address"}, {"id.resp_h": 12}, {"id.orig_p": -1},
    {"id.resp_p": 65536}, {"id.resp_p": False}, {"uid": []},
    {"duration": "0.5"}, {"duration": -0.5}, {"orig_bytes": 1.5}, {"resp_bytes": -1},
    {"orig_pkts": "7"}, {"resp_pkts": False}, {"proto": None},
])
def test_invalid_conn_is_rejected_without_losing_the_next_row(bad):
    damaged, valid = parse(BytesIO(line(**(CONN | bad)) + b"\n" + line(**CONN)))
    assert damaged.error and damaged.fields is None
    assert valid.fields == CONN


@pytest.mark.parametrize("bad", [
    {"method": "GET", "status_code": 0}, {"method": "GET", "status_code": 600},
    {"method": "GET", "request_body_len": False}, {"method": "GET", "response_body_len": -1},
    {"method": "GET", "trans_depth": "1"}, {"method": "GET", "host": {}},
    {"method": "GET", "uri": 4}, {"query": "example.test", "answers": [1]},
    {"query": "example.test", "rcode": True}, {"query": "example.test", "qtype": {}},
])
def test_guard_event_fields_used_by_normalization(bad):
    record, = parse(BytesIO(line(**PAIR, **bad)))
    assert record.error


def test_json_errors_stay_local_and_never_echo_input():
    bad_values = [b'"ts":1', b'"x":NaN', b'"x":[1e9999]', br'"x":"\udfff"',
                  b'"x":"\xff"', b'"x":' + b"[" * 1500 + b"]" * 1500]
    invalid = [line(**CONN)[:-1] + b"," + x + b"}" for x in bad_values]
    rows = list(parse(BytesIO(b"\n".join(invalid + [line(**CONN)]))))
    assert len(rows) == len(invalid) + 1
    assert all(r.error and not r.fields and not r.raw for r in rows[:-1])
    assert rows[-1].fields == CONN


def test_tsv_respects_separators_escapes_types_and_reordered_fields():
    prefix = b"\r\n".join([
        br"#separator \x7c", b"#set_separator|;", b"#empty_field|EMPTY",
        b"#unset_field|NA", b"#path|dns", b"#open|2025-01-02-00-00-00",
        b"#fields|query|id.resp_h|ts|id.orig_h|rcode|qtype|answers|extra|uid|RD",
        b"#types|string|addr|time|addr|count|string|vector[string]|set[string]|string|bool", b"",
    ])
    first = br"x.test|2001:db8::8|1700000000.25|192.0.2.1|0|A|a\x3bb;c|EMPTY|NA|T"
    last = br"y.test|2001:db8::8|0|192.0.2.1|NA|A|EMPTY|tag|EMPTY|F"
    header, row, bad, second = parse(BytesIO(prefix + b"\n".join([first, b"bad", last])))
    assert (header.kind, header.fields, header.error) == ("dns", None, None)
    assert (row.kind, row.format, row.line, row.offset, row.byte_offset) == ("dns", "TSV", 9, 0, len(prefix))
    assert row.raw.encode() == first
    assert row.fields == dict(PAIR, query="x.test", rcode=0, qtype="A", answers=["a;b", "c"],
                              extra=[], uid=None, RD=True)
    assert bad.error and bad.line == 10 and bad.offset == 1
    assert second.offset == 2 and second.fields["rcode"] is None
    assert second.fields["answers"] == [] and second.fields["uid"] == ""
    assert second.fields["ts"] == 0 and second.fields["RD"] is False


def test_tsv_header_only_and_repeated_sections():
    log = (
        b"#path\thttp\n#open\t2025-01-02-00-00-00\n#fields\tts\tmethod\n#types\ttime\tstring\n"
        b"#close\t2025-01-02-00-01-00\n#separator \\x09\n#path\tconn\n"
        b"#fields\tproto\tts\tid.orig_h\tid.resp_h\tid.orig_p\tduration\torig_bytes\n"
        b"#types\tenum\ttime\taddr\taddr\tport\tinterval\tcount\n"
        b"tcp\t2.75\t192.0.2.1\t192.0.2.2\t65535\t-\t0"
    )
    empty, header, row = parse(BytesIO(log))
    assert (empty.kind, empty.format, empty.line, empty.fields, empty.error) == ("http", "TSV", 1, None, None)
    assert header.kind == row.kind == "conn" and row.offset == 0
    assert row.fields["duration"] is None and row.fields["orig_bytes"] == 0
    assert row.fields["id.orig_p"] == 65535


def test_tsv_without_path_infers_http_from_fields():
    row, = parse(BytesIO(
        b"#fields\tmethod\turi\tts\tstatus_code\tid.orig_h\tid.resp_h\n"
        b"GET\t/a\\x09b\t1.5\t599\t192.0.2.1\t192.0.2.2\n"
    ))
    assert row.kind == "http" and row.fields["uri"] == "/a\tb"
    assert row.fields["ts"] == 1.5 and row.fields["status_code"] == 599


@pytest.mark.parametrize("header", [
    b"#path\tssl\n#fields\tts\tid.orig_h\tid.resp_h\tmethod",
    b"#fields\tts\tid.orig_h\tid.resp_h\tmethod\n#types\ttime\taddr\taddr",
    b"#fields\tts\tid.orig_h\tid.resp_h\tmethod\tmethod",
    b"#fields\tts\tid.orig_h\tid.resp_h\tmethod\n#types\ttime\taddr\taddr\tcount",
    b"#open\t2025-01-01-00-00-00",
])
def test_bad_tsv_headers_and_types_never_produce_spurious_events(header):
    log = header + b"\n1\t192.0.2.1\t192.0.2.2\tGET\n"
    rows = list(parse(BytesIO(log)))
    assert rows[-1].line == log.count(b"\n") and rows[-1].offset == 0
    assert all(r.error and r.kind == "" and not r.fields and not r.raw for r in rows)


def test_jsonl_survives_unrelated_hash_prefix_and_bom():
    first = b"\xef\xbb\xbf" + line(**CONN)
    prefix = first + b"\n#damaged\n"
    begin, error, end = parse(BytesIO(prefix + line(**CONN)))
    assert begin.raw.encode() == first and begin.format == "JSONL"
    assert error.error and error.offset == 1
    assert end.fields == CONN and end.offset == 2 and end.byte_offset == len(prefix)


def test_explicit_type_does_not_override_contradictory_evidence():
    bad = line(**PAIR, _path="conn", query="example.test", proto="udp")
    good = line(**PAIR, _path="conn", proto="tcp")
    rejected, valid = parse(BytesIO(bad + b"\n" + good))
    assert rejected.error and rejected.fields is None
    assert valid.kind == "conn"


def test_unsupported_segment_is_isolated_and_valid_tsv_can_follow():
    header = b"#fields\tts\tid.orig_h\tid.resp_h\tquery\n"
    row = b"10\t192.0.2.1\t192.0.2.2\texample.test\n"
    prefix = b"\xef\xbb\xbf#path\tssl\n" + header + row + b"#close\t2025-01-01\n"
    bad, rejected, kind, event = parse(BytesIO(prefix + b"#path\tdns\n" + header + row))
    assert bad.error and rejected.error
    assert kind.kind == event.kind == "dns" and event.offset == 1
    assert event.byte_offset == len(prefix + b"#path\tdns\n" + header)


def test_limit_counts_payload_bytes_not_delimiters_or_following_records():
    exact = line(**CONN)
    damaged, valid = parse(BytesIO(exact + b" \n" + exact + b"\r\n"), max_record_bytes=len(exact))
    assert damaged.error and valid.fields == CONN and valid.offset == 1
    with pytest.raises(ValueError):
        list(parse(BytesIO(exact), max_record_bytes=0))


def test_excessive_column_counts_and_oversized_integers_are_rejected():
    extra = {f"x{i}": "v" for i in range(1024)}
    huge = line(**CONN)[:-1] + b',"counter":' + b"9" * 5000 + b"}"
    wide, invalid, valid = parse(BytesIO(b"\n".join([line(**CONN, **extra), huge, line(**CONN)])))
    assert wide.error and invalid.error and valid.fields == CONN
    names = "\t".join(extra)
    header = f"#fields\tts\tid.orig_h\tid.resp_h\tquery\t{names}\n"
    row = "1\t192.0.2.1\t192.0.2.2\texample.test" + "\tv" * len(extra)
    assert all(r.error for r in parse(BytesIO((header + row).encode())))
