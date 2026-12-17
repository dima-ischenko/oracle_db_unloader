with stmts as (
  select owner,
         object_name,
         object_type,
         type,
         usage_id,
         line,
         col,
         -- 800 chars: SQL VARCHAR2 is 4000 bytes; REGEXP_* also ORA-06502 near that.
         substr(
           nvl(dbms_lob.substr(full_text, 800, 1), text),
           1,
           800
         ) as stmt_src_raw,
         lead(line) over (
           partition by owner, object_name, object_type
           order by line, col
         ) as next_line,
         lead(col) over (
           partition by owner, object_name, object_type
           order by line, col
         ) as next_col
    from dba_statements
   where owner not in ('SYS', 'SYSTEM', 'PUBLIC')
),
dml as (
  select s.owner,
         s.object_name,
         s.object_type,
         s.usage_id,
         s.line,
         s.col,
         -- Up to three source lines: "Insert Into" / "table", "Delete" / "From table",
         -- and "Insert" / "Into" / "table". 250 chars/line keeps LISTAGG under 4000 bytes.
         substr(
           nvl(
             listagg(substr(src.text, 1, 250), chr(32))
               within group (order by src.line),
             chr(32)
           )
           || chr(32)
           || nvl(s.stmt_src_raw, chr(32)),
           1,
           800
         ) as stmt_src,
         s.next_line,
         s.next_col
    from stmts s
    left join dba_source src
      on src.owner = s.owner
     and src.name = s.object_name
     and src.type = s.object_type
     and src.line >= s.line
     and src.line <= s.line + 2
     and (s.next_line is null or src.line < s.next_line)
   where s.type in ('INSERT', 'UPDATE', 'DELETE', 'MERGE')
   group by s.owner,
            s.object_name,
            s.object_type,
            s.usage_id,
            s.line,
            s.col,
            s.stmt_src_raw,
            s.next_line,
            s.next_col
),
assignment_target as (
  select di.declared_owner,
         di.name,
         di.type as ident_type,
         d.owner,
         d.object_name,
         d.object_type
    from dml d
    join dba_identifiers di
      on di.owner = d.owner
     and di.object_name = d.object_name
     and di.object_type = d.object_type
     and di.type in ('TABLE', 'VIEW', 'SYNONYM')
     and di.usage = 'ASSIGNMENT'
     and (di.line > d.line or (di.line = d.line and di.col >= d.col))
     and (d.next_line is null
          or di.line < d.next_line
          or (di.line = d.next_line and di.col < d.next_col))
),
line_reference as (
  select declared_owner,
         name,
         ident_type,
         owner,
         object_name,
         object_type
    from (
      select di.declared_owner,
             di.name,
             di.type as ident_type,
             d.owner,
             d.object_name,
             d.object_type,
             row_number() over (
               partition by d.owner, d.object_name, d.object_type, d.usage_id
               order by di.line, di.col
             ) as rn
        from dml d
        join dba_identifiers di
          on di.owner = d.owner
         and di.object_name = d.object_name
         and di.object_type = d.object_type
         and di.type in ('TABLE', 'VIEW', 'SYNONYM')
         and di.usage = 'REFERENCE'
         and di.line >= d.line
         and di.line <= d.line + 1
         and (d.next_line is null or di.line < d.next_line)
         and (di.line > d.line or di.col >= d.col)
    )
   where rn = 1
),
stmt_text as (
  select owner,
         object_name,
         object_type,
         regexp_replace(
           stmt_src,
           '/\*.*?\*/',
           ' ',
           1,
           0,
           'n'
         ) as text
    from dml
),
parsed_match as (
  select owner,
         object_name,
         object_type,
         regexp_replace(
           regexp_substr(
             text,
             '(insert[[:space:]]+(all[[:space:]]+)?into|delete[[:space:]]+from|delete|update|merge[[:space:]]+into)[[:space:]]+("[^"]+"|[A-Za-z0-9_#$]+)(\.("[^"]+"|[A-Za-z0-9_#$]+))?',
             1,
             1,
             'in'
           ),
           '^(insert[[:space:]]+(all[[:space:]]+)?into|delete[[:space:]]+from|delete|update|merge[[:space:]]+into)[[:space:]]+',
           '',
           1,
           1,
           'in'
         ) as raw_target
    from stmt_text
),
parsed_target as (
  select owner,
         object_name,
         object_type,
         case
           when instr(raw_target, '.') > 0 then
             case
               when raw_target like '"%".%' then
                 substr(raw_target, 2, instr(raw_target, '"', 2) - 2)
               else
                 upper(regexp_substr(raw_target, '^[^.]+'))
             end
           else
             owner
         end as declared_owner,
         case
           when instr(raw_target, '.') > 0 then
             case
               when raw_target like '%."%"' then
                 substr(raw_target, instr(raw_target, '.', -1) + 2,
                        length(raw_target) - instr(raw_target, '.', -1) - 2)
               else
                 upper(regexp_substr(raw_target, '[^.]+$'))
             end
           when raw_target like '"%"' then
             substr(raw_target, 2, length(raw_target) - 2)
           else
             upper(raw_target)
         end as name
    from parsed_match
   where raw_target is not null
     and upper(replace(raw_target, '"')) not in (
           'WITH',
           'SELECT',
           'FROM',
           'INTO',
           'WHERE',
           'SET',
           'USING',
           'VALUES',
           'ALL'
         )
),
target as (
  select declared_owner,
         name,
         ident_type,
         owner,
         object_name,
         object_type
    from assignment_target
  union
  select declared_owner,
         name,
         ident_type,
         owner,
         object_name,
         object_type
    from line_reference
  union
  select declared_owner,
         name,
         cast(null as varchar2(30)) as ident_type,
         owner,
         object_name,
         object_type
    from parsed_target
)
select distinct
       nvl(resolved.table_owner, target.declared_owner) as table_owner,
       nvl(resolved.table_name, target.name) as table_name,
       target.owner,
       target.object_name,
       target.object_type
  from target
  left join dba_synonyms resolved
    on (
         target.ident_type = 'SYNONYM'
         or target.ident_type is null
       )
   and resolved.owner = target.declared_owner
   and resolved.synonym_name = target.name
 where target.declared_owner not in ('SYS', 'SYSTEM', 'PUBLIC')
   and nvl(resolved.table_owner, target.declared_owner) not in (
         'SYS',
         'SYSTEM',
         'PUBLIC'
       )
   and exists (
         select 1
           from dba_tables dt
          where dt.owner = nvl(resolved.table_owner, target.declared_owner)
            and dt.table_name = nvl(resolved.table_name, target.name)
       )
