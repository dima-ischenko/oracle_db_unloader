with stmts as (
  select owner,
         object_name,
         object_type,
         type,
         usage_id,
         line,
         col,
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
  select *
    from stmts
   where type in ('INSERT', 'UPDATE', 'DELETE', 'MERGE')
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
stmt_text as (
  select d.owner,
         d.object_name,
         d.object_type,
         regexp_replace(
           rtrim(s0.text)
           || case
                when s1.text is not null then ' ' || rtrim(s1.text)
              end,
           '/\*.*?\*/',
           ' ',
           1,
           0,
           'n'
         ) as text
    from dml d
    join dba_source s0
      on s0.owner = d.owner
     and s0.name = d.object_name
     and s0.type = d.object_type
     and s0.line = d.line
    left join dba_source s1
      on s1.owner = d.owner
     and s1.name = d.object_name
     and s1.type = d.object_type
     and s1.line = d.line + 1
     and (d.next_line is null or d.line + 1 < d.next_line)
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
