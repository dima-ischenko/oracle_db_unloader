from __future__ import annotations

import re
import time
from pathlib import Path

from sqlalchemy import text

from oracle_db_unloader import Unloader
from oracle_db_unloader.inventory import (
    fetch_inventory,
    max_last_ddl_time,
    normalize_ddl_time,
)
from oracle_db_unloader.state import get_last_unload_at, load_state


def _unload(
    engine,
    tmp_path,
    full=False,
    lookback_minutes=0,
    object_types=None,
    dependencies=False,
):
    client = Unloader(
        engine,
        schemas=['TEST'],
        output_dir=tmp_path,
        max_workers=2,
        object_types=object_types,
    )
    client.ddl(full=full, lookback_minutes=lookback_minutes)
    if dependencies:
        client.dependencies()
    client.custom_sql()


def test_unload_writes_expected_files_and_headers(fresh_schema, tmp_path):
    time.sleep(1.1)
    meta = tmp_path / '_meta'
    meta.mkdir()
    (meta / 'currency.sql').write_text(
        'select :schema as owner, code, name from currency_dict order by code',
        encoding='utf-8',
    )
    _unload(fresh_schema, tmp_path)

    table = Path(tmp_path) / 'test' / 'tables' / 'emp_heap.sql'
    emp_hash = Path(tmp_path) / 'test' / 'tables' / 'emp_hash.sql'
    sales = Path(tmp_path) / 'test' / 'tables' / 'sales_part.sql'
    camel = Path(tmp_path) / 'test' / 'tables' / 'mixedcase_metrics.sql'
    view = Path(tmp_path) / 'test' / 'views' / 'emp_v.sql'
    pkg_s = Path(tmp_path) / 'test' / 'packages' / 'pkg_demo_s.sql'
    dml = Path(tmp_path) / 'test' / '_meta' / 'currency.md'

    for path in (table, emp_hash, sales, camel, view, pkg_s, dml):
        assert path.is_file(), path

    table_sql = table.read_text(encoding='utf-8')
    pkg_sql = pkg_s.read_text(encoding='utf-8')
    assert '\r\r\n' not in pkg_sql
    assert 'create or replace package pkg_demo' in pkg_sql.lower()
    assert 'create table test.' not in table_sql.lower()
    assert 'create table emp_heap' in table_sql.lower()
    assert '"EMP_HEAP"' not in table_sql
    assert '"ID"' not in table_sql

    sales_sql = sales.read_text(encoding='utf-8')
    assert 'ALTER TABLE sales_part MODIFY PARTITION BY RANGE (sale_date)' in sales_sql
    assert 'partition p2024' not in sales_sql.lower()

    hash_sql = emp_hash.read_text(encoding='utf-8')
    assert 'ALTER TABLE emp_hash MODIFY PARTITION BY HASH (id) PARTITIONS 4' in hash_sql

    camel_sql = camel.read_text(encoding='utf-8')
    assert '"MixedCase_metrics"' in camel_sql
    assert '"createdAt"' in camel_sql
    assert '"ID"' not in camel_sql
    assert 'comment on column "MixedCase_metrics"."createdAt"' in camel_sql

    dml_text = dml.read_text(encoding='utf-8')
    assert 'USD' in dml_text
    assert 'null' in dml_text

    table_stamp = get_last_unload_at(load_state(tmp_path, 'TEST'), 'TABLE')
    tables = [
        obj
        for obj in fetch_inventory(fresh_schema, 'TEST')
        if obj.object_type == 'TABLE'
    ]
    assert normalize_ddl_time(table_stamp) == max_last_ddl_time(tables)


def test_incremental_refresh_and_delete(fresh_schema, tmp_path):
    time.sleep(1.1)
    _unload(fresh_schema, tmp_path)

    pkg = Path(tmp_path) / 'test' / 'packages' / 'pkg_demo_s.sql'
    emp = Path(tmp_path) / 'test' / 'tables' / 'emp_heap.sql'
    view = Path(tmp_path) / 'test' / 'views' / 'emp_v.sql'
    emp_before = emp.read_text(encoding='utf-8')

    with fresh_schema.begin() as conn:
        conn.execute(
            text(
                """
                create or replace package pkg_demo as
                  function ping return number;
                  function pong return number;
                end pkg_demo;
                """
            )
        )
        conn.execute(text('drop view emp_v'))

    time.sleep(1.1)
    _unload(fresh_schema, tmp_path)

    assert 'pong' in pkg.read_text(encoding='utf-8').lower()
    assert emp.read_text(encoding='utf-8') == emp_before
    assert not view.exists()


def test_object_type_filter_keeps_other_types(fresh_schema, tmp_path):
    time.sleep(1.1)
    _unload(fresh_schema, tmp_path)
    view = Path(tmp_path) / 'test' / 'views' / 'emp_v.sql'
    assert view.is_file()

    with fresh_schema.begin() as conn:
        conn.execute(text('drop view emp_v'))

    time.sleep(1.1)
    _unload(fresh_schema, tmp_path, object_types=['TABLE'])
    assert view.is_file()

    _unload(fresh_schema, tmp_path, object_types=['VIEW'])
    assert not view.exists()


def test_dependencies_write_view_to_table_paths(fresh_schema, tmp_path):
    time.sleep(1.1)
    _unload(
        fresh_schema,
        tmp_path,
        object_types=['TABLE', 'VIEW', 'PROCEDURE'],
        dependencies=True,
    )

    view_deps = Path(tmp_path) / 'test' / '_deps' / 'views' / 'emp_v.md'
    table_deps = Path(tmp_path) / 'test' / '_deps' / 'tables' / 'emp_heap.md'
    load_deps = Path(tmp_path) / 'test' / '_deps' / 'procedures' / 'p_emp_heap_load.md'
    read_deps = Path(tmp_path) / 'test' / '_deps' / 'procedures' / 'p_emp_heap_read.md'
    assert view_deps.is_file()
    assert table_deps.is_file()
    assert load_deps.is_file()
    assert read_deps.is_file()
    view_text = view_deps.read_text(encoding='utf-8')
    table_text = table_deps.read_text(encoding='utf-8')
    load_text = load_deps.read_text(encoding='utf-8')
    read_text = read_deps.read_text(encoding='utf-8')
    assert '## Downstream' in view_text
    assert '## Downstream writes' not in view_text
    assert '> test.emp_heap(table)' in view_text
    assert 'emp_v(view)' not in view_text
    assert '## Upstream writes' in table_text
    assert 'test.p_emp_heap_load(procedure) >' in table_text
    assert '## Upstream reads' in table_text
    assert '## Upstream\n' not in table_text
    assert 'test.emp_v(view) >' in table_text
    assert 'test.p_emp_heap_read(procedure) >' in table_text
    writes, sep, rest = table_text.partition('## Upstream reads\n')
    assert sep
    assert 'p_emp_heap_load' in writes
    assert 'p_emp_heap_load' not in rest
    assert 'emp_heap(table)' not in table_text
    assert '## Downstream writes' in load_text
    assert '> test.emp_heap(table)' in load_text
    assert '## Downstream reads' not in load_text
    assert '## Downstream\n' not in load_text
    assert '## Downstream reads' in read_text
    assert '> test.emp_heap(table)' in read_text
    assert '## Downstream writes' not in read_text
    assert '## Downstream\n' not in read_text
    assert not (
        Path(tmp_path) / 'test' / '_deps' / 'tables' / 'currency_dict.md'
    ).exists()


def test_dml_targets_ignore_nested_from_tables(fresh_schema, tmp_path):
    time.sleep(1.1)
    _unload(
        fresh_schema,
        tmp_path,
        object_types=['TABLE', 'PROCEDURE'],
        dependencies=True,
    )

    hist_deps = Path(tmp_path) / 'test' / '_deps' / 'tables' / 'emp_hist.md'
    heap_deps = Path(tmp_path) / 'test' / '_deps' / 'tables' / 'emp_heap.md'
    hash_deps = Path(tmp_path) / 'test' / '_deps' / 'tables' / 'emp_hash.md'
    load_deps = Path(tmp_path) / 'test' / '_deps' / 'procedures' / 'p_emp_hist_load.md'
    hist_text = hist_deps.read_text(encoding='utf-8')
    heap_text = heap_deps.read_text(encoding='utf-8')
    hash_text = hash_deps.read_text(encoding='utf-8')
    load_text = load_deps.read_text(encoding='utf-8')

    hist_writes, _, hist_rest = hist_text.partition('## Upstream reads\n')
    assert '## Upstream writes' in hist_writes
    assert 'test.p_emp_hist_load(procedure) >' in hist_writes
    assert 'p_emp_hist_load' not in hist_rest

    heap_writes, _, heap_rest = heap_text.partition('## Upstream reads\n')
    assert 'p_emp_hist_load' not in heap_writes
    assert 'test.p_emp_hist_load(procedure) >' in heap_rest

    assert '## Upstream writes' not in hash_text
    assert 'test.p_emp_hist_load(procedure) >' in hash_text

    load_writes, _, load_rest = load_text.partition('## Downstream reads\n')
    assert '## Downstream writes' in load_writes
    assert '> test.emp_hist(table)' in load_writes
    assert 'emp_heap' not in load_writes
    assert 'emp_hash' not in load_writes
    assert '> test.emp_heap(table)' in load_rest
    assert '> test.emp_hash(table)' in load_rest

    qual_text = (
        Path(tmp_path) / 'test' / '_deps' / 'procedures' / 'p_emp_hist_qual.md'
    ).read_text(encoding='utf-8')
    qual_writes, _, qual_rest = qual_text.partition('## Downstream reads\n')
    assert '## Downstream writes' in qual_writes
    assert '> test.emp_hist(table)' in qual_writes
    assert 'emp_heap' not in qual_writes
    assert 'emp_hash' not in qual_writes
    assert 'p_emp_hist_qual' in hist_writes
    assert 'p_emp_hist_qual' not in hist_rest
    assert 'p_emp_hist_qual' not in heap_writes
    assert 'test.p_emp_hist_qual(procedure) >' in heap_rest


def test_dml_through_synonym_is_write(fresh_schema, tmp_path):
    time.sleep(1.1)
    _unload(
        fresh_schema,
        tmp_path,
        object_types=['TABLE', 'PROCEDURE', 'SYNONYM'],
        dependencies=True,
    )

    heap_text = (
        Path(tmp_path) / 'test' / '_deps' / 'tables' / 'emp_heap.md'
    ).read_text(encoding='utf-8')
    syn_load_text = (
        Path(tmp_path) / 'test' / '_deps' / 'procedures' / 'p_emp_syn_load.md'
    ).read_text(encoding='utf-8')

    heap_writes, _, heap_rest = heap_text.partition('## Upstream reads\n')
    assert 'test.p_emp_syn_load(procedure)' in heap_writes
    assert 'p_emp_syn_load' not in heap_rest

    syn_writes, _, syn_rest = syn_load_text.partition('## Downstream reads\n')
    assert '## Downstream writes' in syn_writes
    assert 'emp_heap(table)' in syn_writes
    assert 'emp_heap' not in syn_rest


HOP_RE = re.compile(r'([a-z0-9_$#.]+(?:\([^)]+\))?)', re.IGNORECASE)


def _direct_hop(line):
    hops = HOP_RE.findall(line.strip())
    if not hops:
        return None
    if line.strip().startswith('>'):
        return hops[0].lower()
    return hops[-1].lower()


def _section_directs(text, title):
    marker = f'## {title}\n'
    if marker not in text:
        return set()
    body = text.split(marker, 1)[1]
    nxt = body.find('\n## ')
    if nxt >= 0:
        body = body[:nxt]
    hops = set()
    for line in body.splitlines():
        if not line.strip():
            continue
        hop = _direct_hop(line)
        if hop:
            hops.add(hop)
    return hops


def _assert_exclusive_deps_tree(tmp_path):
    for path in (Path(tmp_path) / 'test' / '_deps').rglob('*.md'):
        text = path.read_text(encoding='utf-8')
        writes = _section_directs(text, 'Downstream writes') | _section_directs(
            text, 'Upstream writes'
        )
        reads = _section_directs(text, 'Downstream reads') | _section_directs(
            text, 'Upstream reads'
        )
        overlap = writes & reads
        assert not overlap, f'{path}: {overlap}'


def test_dml_statement_shapes_and_exclusive_hops(fresh_schema, tmp_path):
    time.sleep(1.1)
    _unload(
        fresh_schema,
        tmp_path,
        object_types=['TABLE', 'VIEW', 'PROCEDURE', 'SYNONYM'],
        dependencies=True,
    )

    _assert_exclusive_deps_tree(tmp_path)

    shapes_text = (
        Path(tmp_path) / 'test' / '_deps' / 'procedures' / 'p_emp_hist_shapes.md'
    ).read_text(encoding='utf-8')
    shapes_writes, _, shapes_rest = shapes_text.partition('## Downstream reads\n')
    assert '## Downstream writes' in shapes_writes
    assert '> test.emp_hist(table)' in shapes_writes
    assert 'emp_heap' not in shapes_writes
    assert 'emp_hash' not in shapes_writes
    assert '> test.emp_heap(table)' in shapes_rest
    assert '> test.emp_hash(table)' in shapes_rest

    hist_text = (
        Path(tmp_path) / 'test' / '_deps' / 'tables' / 'emp_hist.md'
    ).read_text(encoding='utf-8')
    hist_writes, _, hist_rest = hist_text.partition('## Upstream reads\n')
    assert 'test.p_emp_hist_shapes(procedure) >' in hist_writes
    assert 'p_emp_hist_shapes' not in hist_rest

    heap_text = (
        Path(tmp_path) / 'test' / '_deps' / 'tables' / 'emp_heap.md'
    ).read_text(encoding='utf-8')
    heap_writes, _, heap_rest = heap_text.partition('## Upstream reads\n')
    assert 'p_emp_hist_shapes' not in heap_writes
    assert 'test.p_emp_hist_shapes(procedure) >' in heap_rest

    view_ins_text = (
        Path(tmp_path) / 'test' / '_deps' / 'procedures' / 'p_emp_v_ins.md'
    ).read_text(encoding='utf-8')
    assert '## Downstream writes' not in view_ins_text
    assert '## Downstream reads' in view_ins_text
    assert '> test.emp_v(view)' in view_ins_text
    assert 'p_emp_v_ins' not in heap_writes
    assert 'test.p_emp_v_ins(procedure)' in heap_rest


def test_index_change_rewrites_table(fresh_schema, tmp_path):
    time.sleep(1.1)
    _unload(fresh_schema, tmp_path, object_types=['TABLE'])
    emp = Path(tmp_path) / 'test' / 'tables' / 'emp_heap.sql'
    before = emp.read_text(encoding='utf-8')
    assert 'emp_heap_name_i' not in before.lower()

    with fresh_schema.begin() as conn:
        conn.execute(text('create index emp_heap_name_i on emp_heap (name)'))

    time.sleep(1.1)
    _unload(fresh_schema, tmp_path, object_types=['TABLE'])
    after = emp.read_text(encoding='utf-8')
    assert 'emp_heap_name_i' in after.lower()
