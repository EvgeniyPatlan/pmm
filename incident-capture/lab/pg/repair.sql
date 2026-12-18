-- Undoes what an interrupted plan fault leaves behind: recreates pgbench_accounts_pkey when the table has none.
-- Callers set lock_timeout (psql -v): short for fault.sh's retries, longer for lab.sh's last-resort repair.
SET lock_timeout = :'lock_timeout';
DO $$
BEGIN
  IF to_regclass('public.pgbench_accounts') IS NOT NULL
     AND NOT EXISTS (SELECT FROM pg_constraint WHERE conname = 'pgbench_accounts_pkey') THEN
    ALTER TABLE public.pgbench_accounts ADD CONSTRAINT pgbench_accounts_pkey PRIMARY KEY (aid);
  END IF;
END
$$;
