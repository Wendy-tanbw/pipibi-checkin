-- ============================================================
-- pipibi 签到系统 · Supabase 建表脚本（服务端专用版）
-- 用法：Supabase 控制台 SQL Editor → New query → 全部粘贴 → Run
--
-- 安全模型（2026-12-08 起）：
--   * 浏览器绝不接触 Supabase URL / key
--   * 只有后端 server.py 用 service_role key 读写本表
--   * RLS 开启后不创建任何 anon / authenticated 策略，匿名访问一律拒绝
--   * service_role 绕过 RLS，因此后端密钥必须只存在服务端环境变量里
-- ============================================================

create table if not exists public.pipi_state (
  id bigint primary key default 1,
  data jsonb not null default '{}'::jsonb,
  updated_at bigint not null default 0
);

insert into public.pipi_state (id, data, updated_at)
values (1, '{}'::jsonb, 0)
on conflict (id) do nothing;

alter table public.pipi_state enable row level security;

-- 关键：删除历史上允许匿名读写的策略（这两条正是本次泄露的根源）
drop policy if exists "pipi_anon_all" on public.pipi_state;
drop policy if exists "pipi_secret_guard" on public.pipi_state;
drop policy if exists "pipi_anon_read" on public.pipi_state;

-- 不创建任何 anon / authenticated 策略 —— RLS 开启且无策略即默认拒绝。
-- 后端使用 service_role key，它不受 RLS 限制，可正常读写。

-- 撤销匿名/登录角色的表权限（service_role 属于 service_role，不受影响）
revoke all on public.pipi_state from anon, authenticated;
grant select, insert, update, delete on public.pipi_state to service_role;

-- 如果之前 grant 过 anon，上面 revoke 已收回；再显式确认无残留授权
-- （在 Supabase 中 anon/authenticated 默认通过 public schema 授权，RLS 才是最后防线）

-- 验证：执行下面这句应返回策略列表为空
-- select policyname, roles from pg_policies where schemaname='public' and tablename='pipi_state';

-- ============================================================
-- 服务端使用方式（server.py 环境变量）
--   SUPABASE_URL=https://<project>.supabase.co
--   SUPABASE_SERVICE_KEY=<service_role key>   ← 绝不能下发到浏览器
-- 后端保存快照时使用 updated_at 条件更新实现 CAS：
--   PATCH /rest/v1/pipi_state?id=eq.1&updated_at=eq.<ts>
-- ============================================================

-- ============================================================
-- 线上紧急止血（在 Supabase SQL Editor 立即执行）
-- 目的：让已泄露的 publishable key 立刻失效，阻止继续读取/篡改
-- ============================================================
-- alter table public.pipi_state enable row level security;
-- drop policy if exists "pipi_anon_all" on public.pipi_state;
-- revoke all on public.pipi_state from anon, authenticated;
--
-- 然后到 Project Settings → API 轮换 / 重置 publishable key 与 service_role key。
-- 旧 key 已经出现在对话记录和多台设备，即使收紧策略也必须轮换。
--
-- 数据处置：快照中含明文密码与学生手机号，按已泄露处理。
--   1) 通知相关老师与学生修改密码；
--   2) 密码已在服务端改为 PBKDF2 哈希，首次登录成功即自动升级；
--   3) 手机号属于个人信息，确认是否有对外披露的必要。
