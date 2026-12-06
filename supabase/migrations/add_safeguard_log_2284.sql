-- argus#2284: what the market safeguards said at each round of new buys, and what those buys came to. Written by the agent, read by a person.
-- Additive: no existing table changes.
CREATE TABLE IF NOT EXISTS public.c_safeguard_log (
  id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  created_at    timestamptz NOT NULL DEFAULT now(),
  trade_date    date NOT NULL,
  session_id    text,
  path          text NOT NULL,
  ticker        text,
  rule          text NOT NULL,
  verdict       text NOT NULL,
  price         numeric,
  position_size numeric,
  detail        jsonb NOT NULL DEFAULT '{}'::jsonb,
  outcome_pnl   numeric,
  outcome_kind  text
);
CREATE INDEX IF NOT EXISTS c_safeguard_log_day ON public.c_safeguard_log (trade_date, rule);
-- Same access as the other c_ tables: the public key may read, never write.
REVOKE ALL ON public.c_safeguard_log FROM anon;
GRANT SELECT ON public.c_safeguard_log TO anon;
