-- Owner accounts can be Pro with no Stripe subscription and no success fee.
-- A signed-in user cannot flip this flag.

alter table public.profiles
  add column if not exists billing_comped boolean not null default false;

update public.profiles
set billing_comped = true,
    plan = 'pro',
    updated_at = now()
where id = 'ce92e280-fa71-48b3-bfbc-180bf4f1480a';

drop policy if exists "profiles_update_own_non_billing" on public.profiles;

create policy "profiles_update_own_non_billing" on public.profiles
  for update
  using (auth.uid() = id)
  with check (
    auth.uid() = id
    and plan = (select p.plan from public.profiles p where p.id = auth.uid())
    and coalesce(has_payment_method, false) = (select coalesce(p.has_payment_method, false) from public.profiles p where p.id = auth.uid())
    and coalesce(billing_blocked, false) = (select coalesce(p.billing_blocked, false) from public.profiles p where p.id = auth.uid())
    and coalesce(billing_comped, false) = (select coalesce(p.billing_comped, false) from public.profiles p where p.id = auth.uid())
    and stripe_customer_id is not distinct from (select p.stripe_customer_id from public.profiles p where p.id = auth.uid())
    and stripe_subscription_id is not distinct from (select p.stripe_subscription_id from public.profiles p where p.id = auth.uid())
    and stripe_subscription_status is not distinct from (select p.stripe_subscription_status from public.profiles p where p.id = auth.uid())
  );
