from __future__ import annotations

import logging
import re
from datetime import datetime
from unittest.mock import MagicMock

import pytest

from oracle_db_unloader.dependencies import (
    DML_UNIT_TYPES,
    Node,
    build_graph,
    dependency_rows,
    dump_dependencies,
    fetch_dml_writers,
    format_dep_markdown,
    invert_dml_writers,
    write_schema_dependencies,
)
from oracle_db_unloader.inventory import DbObject


def _edge(src, dst):
    s_owner, s_name, s_type = src
    d_owner, d_name, d_type = dst
    return Node(s_owner, s_name, s_type), Node(d_owner, d_name, d_type)


def _obj(schema, name, object_type, owner=None):
    return DbObject(
        schema=schema,
        owner=owner or schema,
        name=name,
        object_type=object_type,
        last_ddl_time=datetime(2026, 11, 16, 8, 0, 0),
    )


HOP_RE = re.compile(r'([a-z0-9_$#.]+(?:\([^)]+\))?)', re.IGNORECASE)


def _rows_by_type(rows):
    return {
        'upstream': [row for row in rows if row.ref_type == 'upstream'],
        'upstream_write': [row for row in rows if row.ref_type == 'upstream_write'],
        'upstream_read': [row for row in rows if row.ref_type == 'upstream_read'],
        'downstream': [row for row in rows if row.ref_type == 'downstream'],
        'downstream_write': [row for row in rows if row.ref_type == 'downstream_write'],
        'downstream_read': [row for row in rows if row.ref_type == 'downstream_read'],
    }


def _direct_hop(xref_path):
    hops = HOP_RE.findall(xref_path.strip())
    assert hops, xref_path
    if xref_path.strip().startswith('>'):
        return hops[0].lower()
    return hops[-1].lower()


def _assert_exclusive_direct_hops(rows):
    grouped = _rows_by_type(rows)
    writes = {_direct_hop(row.xref_path) for row in grouped['downstream_write']}
    writes.update(_direct_hop(row.xref_path) for row in grouped['upstream_write'])
    reads = {_direct_hop(row.xref_path) for row in grouped['downstream_read']}
    reads.update(_direct_hop(row.xref_path) for row in grouped['upstream_read'])
    assert writes.isdisjoint(reads), writes & reads


def test_direct_downstream_omits_root():
    graph = build_graph(
        [
            _edge(('HR', 'EMP_V', 'VIEW'), ('SCOTT', 'EMP', 'TABLE')),
        ]
    )
    rows = _rows_by_type(dependency_rows(graph, Node('HR', 'EMP_V', 'VIEW')))
    assert [row.xref_path for row in rows['downstream']] == ['> scott.emp(table)']
    assert rows['upstream'] == []


def test_direct_upstream_omits_root():
    graph = build_graph(
        [
            _edge(('HR', 'P_REPORT', 'PROCEDURE'), ('SCOTT', 'EMP_V', 'VIEW')),
        ]
    )
    rows = _rows_by_type(dependency_rows(graph, Node('SCOTT', 'EMP_V', 'VIEW')))
    assert [row.xref_path for row in rows['upstream']] == ['hr.p_report(procedure) >']
    assert rows['downstream'] == []


def test_multihop_and_diamond_paths():
    graph = build_graph(
        [
            _edge(('HR', 'PKG_REPORT', 'PACKAGE BODY'), ('SCOTT', 'EMP_V', 'VIEW')),
            _edge(('SCOTT', 'EMP_V', 'VIEW'), ('SCOTT', 'EMP_V2', 'VIEW')),
            _edge(('SCOTT', 'EMP_V', 'VIEW'), ('SCOTT', 'EMP', 'TABLE')),
            _edge(('SCOTT', 'EMP_V2', 'VIEW'), ('SCOTT', 'EMP', 'TABLE')),
            _edge(('HR', 'DEPT_V', 'VIEW'), ('SCOTT', 'EMP_V', 'VIEW')),
            _edge(('HR', 'DEPT_V2', 'VIEW'), ('HR', 'DEPT_V', 'VIEW')),
            _edge(('HR', 'OTHER_V', 'VIEW'), ('SCOTT', 'EMP_V', 'VIEW')),
        ]
    )
    down = _rows_by_type(
        dependency_rows(graph, Node('HR', 'PKG_REPORT', 'PACKAGE BODY'))
    )['downstream']
    assert [row.xref_path for row in down] == [
        '> scott.emp_v(view) > scott.emp(table)',
        '> scott.emp_v(view) > scott.emp_v2(view) > scott.emp(table)',
    ]

    up = _rows_by_type(dependency_rows(graph, Node('SCOTT', 'EMP_V', 'VIEW')))[
        'upstream'
    ]
    assert [row.xref_path for row in up] == [
        'hr.dept_v2(view) > hr.dept_v(view) >',
        'hr.other_v(view) >',
        'hr.pkg_report(package body) >',
    ]


def test_cycle_does_not_loop():
    graph = build_graph(
        [
            _edge(('A', 'T1', 'TABLE'), ('A', 'T2', 'TABLE')),
            _edge(('A', 'T2', 'TABLE'), ('A', 'T1', 'TABLE')),
        ]
    )
    rows = dependency_rows(graph, Node('A', 'T1', 'TABLE'))
    assert {row.xref_path for row in rows} == {
        'a.t2(table) >',
        '> a.t2(table)',
    }


def test_write_schema_dependencies_layout_and_stale_delete(tmp_path):
    graph = build_graph(
        [
            _edge(('SCOTT', 'EMP_V', 'VIEW'), ('SCOTT', 'EMP', 'TABLE')),
            _edge(('SCOTT', 'PKG_X', 'PACKAGE BODY'), ('SCOTT', 'EMP_V', 'VIEW')),
        ]
    )
    stale = tmp_path / 'scott' / '_deps' / 'views' / 'gone.md'
    stale.parent.mkdir(parents=True)
    stale.write_text('stale\n', encoding='utf-8')
    other_type = tmp_path / 'scott' / '_deps' / 'tables' / 'emp.md'
    other_type.parent.mkdir(parents=True)
    other_type.write_text('keep-if-not-selected\n', encoding='utf-8')
    empty_prev = tmp_path / 'scott' / '_deps' / 'views' / 'lonely.md'
    empty_prev.write_text('was-deps\n', encoding='utf-8')

    written = write_schema_dependencies(
        tmp_path,
        'SCOTT',
        [
            _obj('SCOTT', 'EMP_V', 'VIEW'),
            _obj('SCOTT', 'LONELY', 'VIEW'),
            _obj('SCOTT', 'PKG_X', 'PACKAGE BODY'),
            _obj('SCOTT', 'EMP', 'TABLE'),
        ],
        ['VIEW'],
        graph,
    )
    assert written == 1
    path = tmp_path / 'scott' / '_deps' / 'views' / 'emp_v.md'
    text = path.read_text(encoding='utf-8')
    assert text == (
        '## Downstream\n'
        '\n'
        '> scott.emp(table)\n'
        '\n'
        '## Upstream\n'
        '\n'
        'scott.pkg_x(package body) >\n'
    )
    assert 'scott.emp_v(view)' not in text
    assert not stale.exists()
    assert not empty_prev.exists()
    assert other_type.read_text(encoding='utf-8') == 'keep-if-not-selected\n'
    assert not (tmp_path / 'scott' / '_deps' / 'packages' / 'pkg_x_b.md').exists()


def test_dump_dependencies_fetches_once_and_writes(monkeypatch, tmp_path):
    calls = {'edges': 0, 'inventory': 0}

    def fake_edges(_engine):
        calls['edges'] += 1
        return [
            _edge(('SCOTT', 'EMP_V', 'VIEW'), ('SCOTT', 'EMP', 'TABLE')),
            _edge(('HR', 'EMP_V', 'VIEW'), ('HR', 'EMP', 'TABLE')),
        ]

    def fake_inventory(_engine, schema):
        calls['inventory'] += 1
        return [_obj(schema, 'EMP_V', 'VIEW'), _obj(schema, 'EMP', 'TABLE')]

    monkeypatch.setattr(
        'oracle_db_unloader.dependencies.fetch_dependency_edges', fake_edges
    )
    monkeypatch.setattr(
        'oracle_db_unloader.dependencies.fetch_dml_writers', lambda _engine: None
    )
    monkeypatch.setattr(
        'oracle_db_unloader.dependencies.fetch_inventory', fake_inventory
    )

    dumped = dump_dependencies(
        MagicMock(),
        tmp_path,
        ['scott', 'hr'],
        ['VIEW', 'TABLE'],
        max_workers=3,
    )
    assert dumped == 4
    assert calls == {'edges': 1, 'inventory': 2}
    assert (tmp_path / 'scott' / '_deps' / 'views' / 'emp_v.md').is_file()
    assert (tmp_path / 'hr' / '_deps' / 'tables' / 'emp.md').is_file()
    emp = (tmp_path / 'hr' / '_deps' / 'tables' / 'emp.md').read_text(encoding='utf-8')
    assert '## Upstream writes' not in emp


def test_dump_dependencies_writes_upstream_writes(monkeypatch, tmp_path):
    def fake_edges(_engine):
        return [
            _edge(('SCOTT', 'P_LOAD', 'PROCEDURE'), ('SCOTT', 'EMP', 'TABLE')),
            _edge(('SCOTT', 'EMP_V', 'VIEW'), ('SCOTT', 'EMP', 'TABLE')),
        ]

    def fake_inventory(_engine, schema):
        return [_obj(schema, 'EMP', 'TABLE'), _obj(schema, 'EMP_V', 'VIEW')]

    monkeypatch.setattr(
        'oracle_db_unloader.dependencies.fetch_dependency_edges', fake_edges
    )
    monkeypatch.setattr(
        'oracle_db_unloader.dependencies.fetch_dml_writers',
        lambda _engine: {
            Node('SCOTT', 'EMP', 'TABLE'): frozenset(
                {Node('SCOTT', 'P_LOAD', 'PROCEDURE')}
            )
        },
    )
    monkeypatch.setattr(
        'oracle_db_unloader.dependencies.fetch_inventory', fake_inventory
    )

    dumped = dump_dependencies(
        MagicMock(), tmp_path, ['scott'], ['TABLE', 'VIEW'], max_workers=2
    )
    assert dumped == 2
    table_text = (tmp_path / 'scott' / '_deps' / 'tables' / 'emp.md').read_text(
        encoding='utf-8'
    )
    assert table_text == (
        '## Upstream writes\n'
        '\n'
        'scott.p_load(procedure) >\n'
        '\n'
        '## Upstream reads\n'
        '\n'
        'scott.emp_v(view) >\n'
    )
    view_text = (tmp_path / 'scott' / '_deps' / 'views' / 'emp_v.md').read_text(
        encoding='utf-8'
    )
    assert '## Upstream writes' not in view_text
    assert '## Downstream writes' not in view_text
    assert '## Downstream' in view_text


def test_dump_dependencies_writes_downstream_writes(monkeypatch, tmp_path):
    def fake_edges(_engine):
        return [
            _edge(('SCOTT', 'P_LOAD', 'PROCEDURE'), ('SCOTT', 'EMP', 'TABLE')),
            _edge(('SCOTT', 'P_LOAD', 'PROCEDURE'), ('SCOTT', 'DEPT', 'TABLE')),
            _edge(('SCOTT', 'P_READ', 'PROCEDURE'), ('SCOTT', 'EMP', 'TABLE')),
        ]

    def fake_inventory(_engine, schema):
        return [
            _obj(schema, 'P_LOAD', 'PROCEDURE'),
            _obj(schema, 'P_READ', 'PROCEDURE'),
        ]

    monkeypatch.setattr(
        'oracle_db_unloader.dependencies.fetch_dependency_edges', fake_edges
    )
    monkeypatch.setattr(
        'oracle_db_unloader.dependencies.fetch_dml_writers',
        lambda _engine: {
            Node('SCOTT', 'EMP', 'TABLE'): frozenset(
                {Node('SCOTT', 'P_LOAD', 'PROCEDURE')}
            )
        },
    )
    monkeypatch.setattr(
        'oracle_db_unloader.dependencies.fetch_inventory', fake_inventory
    )

    dumped = dump_dependencies(
        MagicMock(), tmp_path, ['scott'], ['PROCEDURE'], max_workers=2
    )
    assert dumped == 2
    load_text = (tmp_path / 'scott' / '_deps' / 'procedures' / 'p_load.md').read_text(
        encoding='utf-8'
    )
    assert load_text == (
        '## Downstream writes\n'
        '\n'
        '> scott.emp(table)\n'
        '\n'
        '## Downstream reads\n'
        '\n'
        '> scott.dept(table)\n'
    )
    read_text = (tmp_path / 'scott' / '_deps' / 'procedures' / 'p_read.md').read_text(
        encoding='utf-8'
    )
    assert read_text == ('## Downstream reads\n\n> scott.emp(table)\n')
    assert '## Downstream\n' not in load_text
    assert '## Downstream\n' not in read_text


def test_fetch_dml_writers_skips_when_probe_empty():
    engine = MagicMock()
    conn = engine.connect.return_value.__enter__.return_value
    conn.execute.return_value.first.return_value = None
    assert fetch_dml_writers(engine) is None
    conn.execute.assert_called_once()


def test_fetch_dml_writers_maps_table_to_unit():
    engine = MagicMock()
    conn = engine.connect.return_value.__enter__.return_value
    probe = MagicMock()
    probe.first.return_value = (1,)
    conn.execute.side_effect = [
        probe,
        [
            ('SCOTT', 'EMP', 'SCOTT', 'P_LOAD', 'PROCEDURE'),
            ('SCOTT', 'EMP', 'SCOTT', 'PKG_ETL', 'PACKAGE BODY'),
        ],
    ]
    writers = fetch_dml_writers(engine)
    assert writers == {
        Node('SCOTT', 'EMP', 'TABLE'): frozenset(
            {
                Node('SCOTT', 'P_LOAD', 'PROCEDURE'),
                Node('SCOTT', 'PKG_ETL', 'PACKAGE BODY'),
            }
        )
    }
    assert conn.execute.call_count == 2


def test_format_dep_markdown_omits_empty_section():
    graph = build_graph([_edge(('HR', 'EMP_V', 'VIEW'), ('SCOTT', 'EMP', 'TABLE'))])
    rows = dependency_rows(graph, Node('HR', 'EMP_V', 'VIEW'))
    assert format_dep_markdown(rows) == ('## Downstream\n\n> scott.emp(table)\n')


def test_table_writers_split_from_upstream():
    graph = build_graph(
        [
            _edge(('SCOTT', 'P_LOAD', 'PROCEDURE'), ('SCOTT', 'EMP', 'TABLE')),
            _edge(('SCOTT', 'P_READ', 'PROCEDURE'), ('SCOTT', 'EMP', 'TABLE')),
            _edge(('HR', 'EMP_V', 'VIEW'), ('SCOTT', 'EMP', 'TABLE')),
            _edge(('HR', 'P_REPORT', 'PROCEDURE'), ('HR', 'EMP_V', 'VIEW')),
        ]
    )
    writers = {
        Node('SCOTT', 'EMP', 'TABLE'): frozenset({Node('SCOTT', 'P_LOAD', 'PROCEDURE')})
    }
    rows = _rows_by_type(dependency_rows(graph, Node('SCOTT', 'EMP', 'TABLE'), writers))
    assert [row.xref_path for row in rows['upstream_write']] == [
        'scott.p_load(procedure) >'
    ]
    assert [row.xref_path for row in rows['upstream_read']] == [
        'hr.p_report(procedure) > hr.emp_v(view) >',
        'scott.p_read(procedure) >',
    ]
    assert rows['upstream'] == []
    _assert_exclusive_direct_hops(
        dependency_rows(graph, Node('SCOTT', 'EMP', 'TABLE'), writers)
    )
    assert format_dep_markdown(
        dependency_rows(graph, Node('SCOTT', 'EMP', 'TABLE'), writers)
    ) == (
        '## Upstream writes\n'
        '\n'
        'scott.p_load(procedure) >\n'
        '\n'
        '## Upstream reads\n'
        '\n'
        'hr.p_report(procedure) > hr.emp_v(view) >\n'
        'scott.p_read(procedure) >\n'
    )


def test_package_body_dml_marks_whole_unit():
    graph = build_graph(
        [
            _edge(('SCOTT', 'PKG_ETL', 'PACKAGE BODY'), ('SCOTT', 'EMP', 'TABLE')),
            _edge(('SCOTT', 'P_READ', 'PROCEDURE'), ('SCOTT', 'EMP', 'TABLE')),
        ]
    )
    writers = {
        Node('SCOTT', 'EMP', 'TABLE'): frozenset(
            {Node('SCOTT', 'PKG_ETL', 'PACKAGE BODY')}
        )
    }
    rows = _rows_by_type(dependency_rows(graph, Node('SCOTT', 'EMP', 'TABLE'), writers))
    assert [row.xref_path for row in rows['upstream_write']] == [
        'scott.pkg_etl(package body) >'
    ]
    assert [row.xref_path for row in rows['upstream_read']] == [
        'scott.p_read(procedure) >'
    ]
    assert rows['upstream'] == []


def test_writers_none_or_missing_keeps_single_upstream():
    graph = build_graph(
        [
            _edge(('SCOTT', 'P_LOAD', 'PROCEDURE'), ('SCOTT', 'EMP', 'TABLE')),
            _edge(('HR', 'EMP_V', 'VIEW'), ('SCOTT', 'EMP', 'TABLE')),
        ]
    )
    table = Node('SCOTT', 'EMP', 'TABLE')
    expected = [
        'hr.emp_v(view) >',
        'scott.p_load(procedure) >',
    ]
    none_rows = _rows_by_type(dependency_rows(graph, table, None))
    assert [row.xref_path for row in none_rows['upstream']] == expected
    assert none_rows['upstream_write'] == []
    assert none_rows['upstream_read'] == []
    none_text = format_dep_markdown(dependency_rows(graph, table, None))
    assert '## Upstream writes' not in none_text
    assert '## Upstream reads' not in none_text
    assert '## Upstream\n' in none_text

    empty_rows = _rows_by_type(dependency_rows(graph, table, {}))
    assert empty_rows['upstream'] == []
    assert empty_rows['upstream_write'] == []
    assert [row.xref_path for row in empty_rows['upstream_read']] == expected
    empty_text = format_dep_markdown(dependency_rows(graph, table, {}))
    assert '## Upstream writes' not in empty_text
    assert '## Upstream\n' not in empty_text
    assert '## Upstream reads\n' in empty_text

    view_rows = dependency_rows(
        graph,
        Node('HR', 'EMP_V', 'VIEW'),
        {
            table: frozenset({Node('SCOTT', 'P_LOAD', 'PROCEDURE')}),
        },
    )
    assert '## Upstream writes' not in format_dep_markdown(view_rows)
    assert '## Downstream writes' not in format_dep_markdown(view_rows)
    assert '## Downstream reads' not in format_dep_markdown(view_rows)
    assert '## Downstream\n' in format_dep_markdown(view_rows)


def test_write_classified_by_path_not_first_edge():
    graph = build_graph(
        [
            _edge(('SCOTT', 'EMP_V', 'VIEW'), ('SCOTT', 'EMP', 'TABLE')),
            _edge(('SCOTT', 'P_LOAD', 'PROCEDURE'), ('SCOTT', 'EMP_V', 'VIEW')),
            _edge(('SCOTT', 'P_READ', 'PROCEDURE'), ('SCOTT', 'EMP_V', 'VIEW')),
            _edge(('SCOTT', 'SYN_EMP', 'SYNONYM'), ('SCOTT', 'DEPT', 'TABLE')),
            _edge(
                ('SCOTT', 'P_DEPT_LOAD', 'PROCEDURE'), ('SCOTT', 'SYN_EMP', 'SYNONYM')
            ),
        ]
    )
    writers = {
        Node('SCOTT', 'EMP', 'TABLE'): frozenset(
            {Node('SCOTT', 'P_LOAD', 'PROCEDURE')}
        ),
        Node('SCOTT', 'DEPT', 'TABLE'): frozenset(
            {Node('SCOTT', 'P_DEPT_LOAD', 'PROCEDURE')}
        ),
    }
    emp_rows = _rows_by_type(
        dependency_rows(graph, Node('SCOTT', 'EMP', 'TABLE'), writers)
    )
    assert emp_rows['upstream_write'] == []
    assert [row.xref_path for row in emp_rows['upstream_read']] == [
        'scott.p_load(procedure) > scott.emp_v(view) >',
        'scott.p_read(procedure) > scott.emp_v(view) >',
    ]

    load_rows = _rows_by_type(
        dependency_rows(graph, Node('SCOTT', 'P_LOAD', 'PROCEDURE'), writers)
    )
    assert load_rows['downstream_write'] == []
    assert [row.xref_path for row in load_rows['downstream_read']] == [
        '> scott.emp_v(view) > scott.emp(table)'
    ]

    dept_rows = _rows_by_type(
        dependency_rows(graph, Node('SCOTT', 'DEPT', 'TABLE'), writers)
    )
    assert [row.xref_path for row in dept_rows['upstream_write']] == [
        'scott.p_dept_load(procedure) > scott.syn_emp(synonym) >'
    ]
    dept_load_rows = _rows_by_type(
        dependency_rows(graph, Node('SCOTT', 'P_DEPT_LOAD', 'PROCEDURE'), writers)
    )
    assert [row.xref_path for row in dept_load_rows['downstream_write']] == [
        '> scott.syn_emp(synonym) > scott.dept(table)'
    ]


def test_invert_dml_writers_maps_unit_to_tables():
    writers = {
        Node('SCOTT', 'EMP', 'TABLE'): frozenset(
            {
                Node('SCOTT', 'P_LOAD', 'PROCEDURE'),
                Node('SCOTT', 'PKG_ETL', 'PACKAGE BODY'),
            }
        ),
        Node('SCOTT', 'DEPT', 'TABLE'): frozenset({Node('SCOTT', 'P_LOAD', 'PROCEDURE')}),
    }
    assert invert_dml_writers(None) is None
    assert invert_dml_writers(writers) == {
        Node('SCOTT', 'P_LOAD', 'PROCEDURE'): frozenset(
            {Node('SCOTT', 'EMP', 'TABLE'), Node('SCOTT', 'DEPT', 'TABLE')}
        ),
        Node('SCOTT', 'PKG_ETL', 'PACKAGE BODY'): frozenset(
            {Node('SCOTT', 'EMP', 'TABLE')}
        ),
    }


def test_dml_unit_writers_split_from_downstream():
    graph = build_graph(
        [
            _edge(('SCOTT', 'P_LOAD', 'PROCEDURE'), ('SCOTT', 'EMP', 'TABLE')),
            _edge(('SCOTT', 'P_LOAD', 'PROCEDURE'), ('SCOTT', 'DEPT', 'TABLE')),
            _edge(('SCOTT', 'P_LOAD', 'PROCEDURE'), ('HR', 'EMP_V', 'VIEW')),
            _edge(('HR', 'EMP_V', 'VIEW'), ('SCOTT', 'EMP', 'TABLE')),
            _edge(('SCOTT', 'P_READ', 'PROCEDURE'), ('SCOTT', 'EMP', 'TABLE')),
            _edge(('HR', 'P_REPORT', 'PROCEDURE'), ('HR', 'EMP_V', 'VIEW')),
        ]
    )
    writers = {
        Node('SCOTT', 'EMP', 'TABLE'): frozenset({Node('SCOTT', 'P_LOAD', 'PROCEDURE')})
    }
    load_rows = _rows_by_type(
        dependency_rows(graph, Node('SCOTT', 'P_LOAD', 'PROCEDURE'), writers)
    )
    assert [row.xref_path for row in load_rows['downstream_write']] == [
        '> scott.emp(table)'
    ]
    assert [row.xref_path for row in load_rows['downstream_read']] == [
        '> hr.emp_v(view) > scott.emp(table)',
        '> scott.dept(table)',
    ]
    assert load_rows['downstream'] == []
    _assert_exclusive_direct_hops(
        dependency_rows(graph, Node('SCOTT', 'P_LOAD', 'PROCEDURE'), writers)
    )
    table_rows = dependency_rows(graph, Node('SCOTT', 'EMP', 'TABLE'), writers)
    _assert_exclusive_direct_hops(table_rows)
    emp_grouped = _rows_by_type(table_rows)
    assert [row.xref_path for row in emp_grouped['upstream_write']] == [
        'scott.p_load(procedure) >'
    ]
    assert 'scott.p_load(procedure) > hr.emp_v(view) >' in [
        row.xref_path for row in emp_grouped['upstream_read']
    ]
    assert format_dep_markdown(
        dependency_rows(graph, Node('SCOTT', 'P_LOAD', 'PROCEDURE'), writers)
    ) == (
        '## Downstream writes\n'
        '\n'
        '> scott.emp(table)\n'
        '\n'
        '## Downstream reads\n'
        '\n'
        '> hr.emp_v(view) > scott.emp(table)\n'
        '> scott.dept(table)\n'
    )

    read_rows = _rows_by_type(
        dependency_rows(graph, Node('SCOTT', 'P_READ', 'PROCEDURE'), writers)
    )
    assert read_rows['downstream_write'] == []
    assert [row.xref_path for row in read_rows['downstream_read']] == [
        '> scott.emp(table)'
    ]
    assert read_rows['downstream'] == []


def test_downstream_split_only_for_dml_units():
    for object_type in sorted(DML_UNIT_TYPES):
        unit = Node('SCOTT', 'P_LOAD', object_type)
        graph = build_graph(
            [_edge(('SCOTT', 'P_LOAD', object_type), ('SCOTT', 'EMP', 'TABLE'))]
        )
        writers = {Node('SCOTT', 'EMP', 'TABLE'): frozenset({unit})}
        text = format_dep_markdown(dependency_rows(graph, unit, writers))
        assert '## Downstream writes\n' in text
        assert '## Downstream\n' not in text

    writers = {
        Node('SCOTT', 'EMP', 'TABLE'): frozenset({Node('SCOTT', 'P_LOAD', 'PROCEDURE')})
    }
    for object_type in ('PACKAGE', 'VIEW', 'TABLE'):
        graph = build_graph(
            [_edge(('SCOTT', 'P_LOAD', object_type), ('SCOTT', 'EMP', 'TABLE'))]
        )
        text = format_dep_markdown(
            dependency_rows(graph, Node('SCOTT', 'P_LOAD', object_type), writers)
        )
        assert '## Downstream writes' not in text
        assert '## Downstream reads' not in text
        assert '## Downstream\n' in text


def test_writers_none_or_missing_keeps_single_downstream():
    graph = build_graph(
        [
            _edge(('SCOTT', 'P_LOAD', 'PROCEDURE'), ('SCOTT', 'EMP', 'TABLE')),
            _edge(('SCOTT', 'P_LOAD', 'PROCEDURE'), ('SCOTT', 'DEPT', 'TABLE')),
        ]
    )
    proc = Node('SCOTT', 'P_LOAD', 'PROCEDURE')
    expected = ['> scott.dept(table)', '> scott.emp(table)']
    none_rows = _rows_by_type(dependency_rows(graph, proc, None))
    assert [row.xref_path for row in none_rows['downstream']] == expected
    assert none_rows['downstream_write'] == []
    assert none_rows['downstream_read'] == []
    none_text = format_dep_markdown(dependency_rows(graph, proc, None))
    assert '## Downstream writes' not in none_text
    assert '## Downstream reads' not in none_text
    assert '## Downstream\n' in none_text

    empty_rows = _rows_by_type(dependency_rows(graph, proc, {}))
    assert empty_rows['downstream'] == []
    assert empty_rows['downstream_write'] == []
    assert [row.xref_path for row in empty_rows['downstream_read']] == expected
    empty_text = format_dep_markdown(dependency_rows(graph, proc, {}))
    assert '## Downstream writes' not in empty_text
    assert '## Downstream\n' not in empty_text
    assert '## Downstream reads\n' in empty_text


def test_write_schema_dependencies_logs_workers(tmp_path, caplog):
    graph = build_graph(
        [
            _edge(('SCOTT', 'EMP_V', 'VIEW'), ('SCOTT', 'EMP', 'TABLE')),
            _edge(('SCOTT', 'DEPT_V', 'VIEW'), ('SCOTT', 'DEPT', 'TABLE')),
        ]
    )
    caplog.set_level(logging.INFO, logger='oracle_db_unloader')
    written = write_schema_dependencies(
        tmp_path,
        'SCOTT',
        [
            _obj('SCOTT', 'EMP_V', 'VIEW'),
            _obj('SCOTT', 'DEPT_V', 'VIEW'),
            _obj('SCOTT', 'EMP', 'TABLE'),
        ],
        ['VIEW'],
        graph,
        max_workers=5,
    )
    assert written == 2
    assert 'dependencies schema SCOTT: inventory=3 selected=2 workers=2' in caplog.text
    assert (tmp_path / 'scott' / '_deps' / 'views' / 'emp_v.md').is_file()
    assert (tmp_path / 'scott' / '_deps' / 'views' / 'dept_v.md').is_file()


def test_write_schema_dependencies_failure_stops_remaining(monkeypatch, tmp_path):
    graph = build_graph(
        [
            _edge(('SCOTT', 'T1', 'TABLE'), ('SCOTT', 'T2', 'TABLE')),
            _edge(('SCOTT', 'T2', 'TABLE'), ('SCOTT', 'T3', 'TABLE')),
        ]
    )
    written = []

    def fake_write(output_dir, obj, _graph, _writers=None, _written=None):
        written.append(obj.name)
        if obj.name == 'T1':
            raise RuntimeError('boom')
        return obj.deps_relpath, 1

    monkeypatch.setattr(
        'oracle_db_unloader.dependencies._write_object_deps', fake_write
    )
    with pytest.raises(RuntimeError, match='TABLE SCOTT.T1'):
        write_schema_dependencies(
            tmp_path,
            'SCOTT',
            [_obj('SCOTT', 'T1', 'TABLE'), _obj('SCOTT', 'T2', 'TABLE')],
            ['TABLE'],
            graph,
            max_workers=1,
        )
    assert written == ['T1']
