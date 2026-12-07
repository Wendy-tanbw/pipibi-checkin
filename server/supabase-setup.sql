-- ============================================================
-- pipibi 签到系统 · Supabase 建表脚本（多端共享版）
-- 用法：在 Supabase 控制台左侧 SQL Editor → New query → 粘贴全部内容 → Run
-- 只需执行一次。执行后回到应用「管理 → 系统维护 → 云端同步设置」
-- 填入 Project URL 和 publishable key 即可。
-- ============================================================

-- 单表存放整个应用数据快照（jsonb），无需拆表，业务代码零改动
create table if not exists public.pipi_state (
  id bigint primary key default 1,
  data jsonb not null default '{}'::jsonb,
  updated_at bigint not null default 0
);

-- 插入初始行；已有则不动
insert into public.pipi_state (id, data, updated_at)
values (1, '{}'::jsonb, 0)
on conflict (id) do nothing;

-- 开启行级安全
alter table public.pipi_state enable row level security;

-- ------------------------------------------------------------
-- 方案 A（默认，最省事）：允许匿名读写
-- 应用使用 publishable/anon key。多端同时写入靠客户端
-- 「三方合并 + updated_at 条件更新」保证不互相覆盖。
-- 注意：拿到 URL + key 的人可以读写这份数据，链接不要公开发布。
-- ------------------------------------------------------------
drop policy if exists "pipi_anon_all" on public.pipi_state;
create policy "pipi_anon_all"
  on public.pipi_state for all
  to anon, authenticated
  using (true)
  with check (true);

-- ------------------------------------------------------------
-- 方案 B（可选，更安全）：加一道口令
-- 如果担心链接外流，执行下面这段，把 YOUR_SECRET 换成自己的口令，
-- 并在应用「云端同步设置」里填写同一个口令。
-- 启用后必须删掉方案 A 的策略，否则口令不生效。
-- ------------------------------------------------------------
-- drop policy if exists "pipi_anon_all" on public.pipi_state;
-- drop policy if exists "pipi_secret_guard" on public.pipi_state;
-- create policy "pipi_secret_guard"
--   on public.pipi_state for all
--   to anon, authenticated
--   using (coalesce(current_setting('request.headers', true)::json ->> 'x-app-secret', '') = 'YOUR_SECRET')
--   with check (coalesce(current_setting('request.headers', true)::json ->> 'x-app-secret', '') = 'YOUR_SECRET');

-- Grant 必要权限（ Supabase 默认已给 anon，这里显式确保）
grant select, insert, update, delete on public.pipi_state to anon, authenticated;

-- 验证：执行下面这句应返回一行 id=1
-- select id, updated_at, jsonb_array_length(coalesce(data->'students','[]'::jsonb)) as students from public.pipi_state;
