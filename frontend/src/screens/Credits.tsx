import { useCallback, useEffect, useState } from "react";
import { api, type CreditKey, type Credits as CreditsData, type Prepaid as PrepaidData } from "../api";
import Bars, { type BarPoint } from "../components/Bars";
import MonthLine from "../components/MonthLine";
import { fmtInt, fmtUsd, fmtUsdShort, pct } from "../lib";
import { Meter } from "./Quota";

/* The Credits tab: one provider at a time (#77). ElevenLabs meters a month of credits; OpenRouter and OpenAI are
   paid ahead, so theirs is a balance that runs down (Prepaid, below).

   The ElevenLabs month (#73), on its own tab (#75). ElevenLabs meters its plans in credits a month and says so through
   its own API: the collector reads the count and the daily stats, the hub lays them against the
   month. The Claude week's treatment: the figure, the meter against an even month, where the
   month's own rate lands by the reset, and the days the credits went. */

/** The month read, for the header's label. */
export type CreditsMonth = { start: string; reset: string; tz: string };

const FILL = "var(--h-elevenlabs)";
/** a meter this full turns red (#79) */
const ALARM_PCT = 90;

const left = (days: number) => {
  const h = Math.max(0, Math.round(days * 24));
  return h >= 24 ? `${Math.floor(h / 24)}d ${h % 24}h` : `${h}h`;
};

export type CreditsProvider = "elevenlabs" | "openrouter" | "openai";

export default function Credits({ provider, onMonth }: { provider: CreditsProvider; onMonth: (m: CreditsMonth | null) => void }) {
  if (provider === "elevenlabs") return <ElevenLabs onMonth={onMonth} />;
  return <Prepaid key={provider} provider={provider} onMonth={onMonth} />;
}

function ElevenLabs({ onMonth }: { onMonth: (m: CreditsMonth | null) => void }) {
  const [c, setC] = useState<CreditsData | null>(null);
  const [error, setError] = useState<string | null>(null);
  const load = useCallback(() => {
    api.credits()
      .then((d) => { setC(d); setError(null); onMonth(d.window ? { start: d.window.start, reset: d.window.reset, tz: d.tz } : null); })
      .catch((e) => setError(String(e.message ?? e)));
  }, [onMonth]);
  useEffect(() => { load(); const t = setInterval(load, 60_000); return () => clearInterval(t); }, [load]);

  if (error) return <p className="err">The hub did not answer ({error}). Retrying every minute.</p>;
  if (!c) return <p className="empty">Reading the credits…</p>;
  if (!c.reading || !c.window) {
    return (
      <p className="empty">
        No ElevenLabs reading yet. On the machine that holds the key, run the collector
        with <span className="mono">credits --elevenlabs-env FILE</span>; <span className="mono">run</span> then
        sends the credits every 15 minutes.
      </p>
    );
  }
  return <div className="quota credits"><Month c={c} /></div>;
}

/** An amount in cents, whole units without decimals: 26400 usd → $264. */
function money(cents: number, currency: string): string {
  return new Intl.NumberFormat("en-US", { style: "currency", currency: currency.toUpperCase(),
    minimumFractionDigits: cents % 100 ? 2 : 0, maximumFractionDigits: 2 }).format(cents / 100);
}

/** "27 Nov" in the given zone. */
function dayMonth(iso: string, tz: string): string {
  return new Date(iso).toLocaleDateString("en-GB", { timeZone: tz, day: "numeric", month: "short" });
}

/** The day of the month as "27th", for "121,000 on the 27th". */
function ordinal(iso: string, tz: string): string {
  const d = Number(new Date(iso).toLocaleDateString("en-GB", { timeZone: tz, day: "numeric" }));
  const tail = d % 100 >= 11 && d % 100 <= 13 ? "th" : ["th", "st", "nd", "rd"][d % 10] ?? "th";
  return `${d}${tail}`;
}

function Month({ c }: { c: CreditsData }) {
  const tz = c.tz;
  const when = (iso: string) => new Date(iso).toLocaleString("en-GB", {
    timeZone: tz, weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
  const dayDate = (iso: string) => new Date(iso).toLocaleDateString("en-GB", { timeZone: tz, weekday: "short", day: "numeric", month: "short" });
  const w = c.window!;
  const r = c.reading!;
  const p = c.pace ?? null;
  const used = c.used ?? null;
  const limit = c.limit ?? 0;
  const plan = `${c.label}${c.plan_label ? ` ${c.plan_label}` : ""}`;
  // a yearly plan still refreshes its credits every month (#103): say both, as the provider does
  const b = c.billing ?? null;
  const billed = b?.period === "annual" ? "yearly plan" : b?.period === "monthly" ? "monthly plan" : null;
  const refresh = b?.refresh === "monthly" ? "credits refresh monthly" : b?.refresh === "annual" ? "credits refresh yearly" : null;
  const price = b?.price_cents != null && b.currency ? money(b.price_cents, b.currency) : null;
  const renews = b?.renews_at
    ? `${dayDate(b.renews_at)} ${new Date(b.renews_at).toLocaleDateString("en-GB", { timeZone: tz, year: "numeric" })}` : null;
  // Paid once a year, credits month by month (#107): the kicker names the year, and "the reset" is only the
  // monthly refresh, so it is said as a day and never next to the plan, where it read as the subscription ending.
  const yearly = b?.period === "annual" && b?.refresh === "monthly";
  const kicker = yearly
    ? [plan, `paid yearly${price ? `, ${price}` : ""}`, renews && `renews ${renews}`].filter(Boolean).join(" · ")
    : `${billed || refresh ? [plan, billed, refresh].filter(Boolean).join(" · ") : `${plan}, this month`} · resets ${when(w.reset)} · ${left(w.days_left)} left`;
  const resetDay = dayMonth(w.reset, tz);
  const byReset = yearly ? `by ${resetDay}` : "by the reset";
  const toReset = yearly ? `to ${resetDay}` : "to the reset";
  const split = c.split ?? null;
  const tone = p?.status === "ahead" ? "over" : p?.status === "behind" ? "under" : undefined;
  const early = p?.runs_out_at ? (Date.parse(w.reset) - Date.parse(p.runs_out_at)) / 86_400_000 : null;
  const monthUsed = (c.days ?? []).reduce((a, d) => a + d.used, 0);
  const keys = c.keys ?? [];
  // the key that reaches its cap first, if one does before the reset (#99)
  const firstOut = keys.filter((k) => k.runs_out_at).sort((a, b) => Date.parse(a.runs_out_at!) - Date.parse(b.runs_out_at!))[0];

  // days are UTC, as ElevenLabs counts them; the label is the day of the month
  const points: BarPoint[] = (c.days ?? []).map((d) => {
    const at = `${d.day}T12:00:00Z`;
    return {
      key: d.day,
      label: String(Number(d.day.slice(8))),
      title: `${dayDate(at)}${d.current ? " (today, so far)" : ""}`,
      value: d.used, tokens: d.used, cost_eur: 0,
      note: `${fmtInt(d.used)} credits · ${pct(d.used, Math.max(monthUsed, 1)).toFixed(0)}% of the month's`,
      fill: d.future ? "var(--surface-2)" : FILL,
    };
  });

  return (
    <>
      <section className="reading">
        <div className="reading-label">{kicker}</div>
        <div className="quota-figure">
          <span className="quota-pct">{c.used_pct == null ? "—" : `${c.used_pct.toFixed(0)}%`}</span>
          <span className="quota-of">
            {used === null ? <>the count reset after the last reading · the next one comes within 15 minutes</>
              : <>of {yearly ? "this" : "the"} month's credits used · {w.elapsed_pct.toFixed(0)}% of the month gone</>}
          </span>
        </div>
        {yearly ? (
          <div className="reading-split">
            Paying yearly still brings the credits month by month
            {split ? <>: <b>{fmtInt(split.plan)}</b> on the {ordinal(w.reset, tz)}</> : null}.
            This month, {dayMonth(w.start, tz)} → {resetDay}, holds <b>{fmtInt(limit)}</b>
            {split && split.carried > 0 && <> ({fmtInt(split.plan)} + {fmtInt(split.carried)} left over from earlier months)</>}.
            The next {split ? <b>{fmtInt(split.plan)}</b> : "credits"} arrive <b>{when(w.reset)}</b>, in {left(w.days_left)}.
          </div>
        ) : split && (
          <div className="reading-split">
            {fmtInt(limit)} this month: <b>{fmtInt(split.plan)}</b> from the plan
            {split.carried > 0 && <> + <b>{fmtInt(split.carried)}</b> carried over</>}
            {split.plan_used_pct != null && <> · <b>{split.plan_used_pct.toFixed(0)}%</b> of the plan&apos;s own credits used</>}
          </div>
        )}
        <Meter used={c.used_pct ?? null} elapsed={w.elapsed_pct} projected={p?.projected_pct ?? null}
               anchored={used !== null} live span="month" alarm={(c.used_pct ?? 0) >= ALARM_PCT} />
        {used !== null && (
          <ul className="meter-legend" aria-label="What the bar shows">
            <li><i className="k-used" />used, {fmtInt(used)}</li>
            {p?.projected_pct != null && p.projected_pct > (c.used_pct ?? 0) && (
              <li><i className="k-proj" />where the month lands at this rate, {Math.min(100, p.projected_pct).toFixed(0)}%</li>
            )}
            <li><i className="k-now" />now: an even month would have used {w.elapsed_pct.toFixed(0)}%</li>
            <li>the full bar: this month&apos;s {fmtInt(limit)} credits</li>
          </ul>
        )}
        <div className="reading-meta">
          {r.stale && <span className="pace-chip over">stale · read {when(r.at)}</span>}
          {p && (
            <span className={`pace-chip${tone ? ` ${tone}` : ""}`}>
              {p.status === "on" ? "on an even month's pace" : `${Math.abs(p.delta_pts).toFixed(0)} pts ${p.status === "ahead" ? "above" : "under"} an even month`}
            </span>
          )}
          {firstOut && (
            <span className="pace-chip over">
              {firstOut.name} {firstOut.cap != null && firstOut.used >= firstOut.cap ? "is at its cap" : `reaches its cap ${dayDate(firstOut.runs_out_at!)}`}
            </span>
          )}
          {p?.runs_out_at && early !== null ? (
            <span className="rank-sub">
              {used !== null && used >= limit ? "used up" : `at this rate, used up ${dayDate(p.runs_out_at)}`}
              {early >= 1 ? `, ${left(early)} before ${yearly ? resetDay : "the reset"}` : `, just before ${yearly ? resetDay : "the reset"}`}
            </span>
          ) : p?.projected_pct != null && !yearly && (
            <span className="rank-sub">at this rate, {p.projected_pct.toFixed(0)}% {byReset}</span>
          )}
          {(price || renews) && !yearly && (
            <span className="rank-sub">
              {billed ? `${billed[0].toUpperCase()}${billed.slice(1)}` : "Plan"}
              {price && `, ${price}${b?.period === "annual" ? " a year" : b?.period === "monthly" ? " a month" : ""}`}
              {renews && `, renews ${renews}`}
            </span>
          )}
          <span className="rank-sub">read {when(r.at)} on <span className="mono">{r.machine}</span></span>
        </div>
      </section>

      <section className="section bare">
        <div className="rail lift">
          <div className="stat">
            <div className="stat-label">Used this month</div>
            <div className="stat-value">{used === null ? "—" : fmtInt(used)}</div>
            <div className="stat-sub">of {fmtInt(limit)} credits</div>
          </div>
          <div className="stat">
            <div className="stat-label">Left</div>
            <div className={`stat-value${c.left === 0 ? " over" : ""}`}>{c.left == null ? "—" : fmtInt(c.left)}</div>
            <div className="stat-sub">
              {c.per_day_to_reset != null ? `${fmtInt(c.per_day_to_reset)} a day lasts ${toReset}` : `until ${dayDate(w.reset)}`}
            </div>
          </div>
          <div className="stat">
            <div className="stat-label">Per day</div>
            <div className="stat-value">{p?.per_day != null ? fmtInt(p.per_day) : "—"}</div>
            <div className="stat-sub">this month · last 7 days {fmtInt(c.recent_per_day ?? 0)}</div>
          </div>
          <div className="stat">
            <div className="stat-label">{byReset[0].toUpperCase()}{byReset.slice(1)}</div>
            <div className={`stat-value${p?.projected_used != null && p.projected_used > limit ? " over" : ""}`}>
              {p?.projected_used != null ? `≈ ${fmtInt(p.projected_used)}` : "—"}
            </div>
            <div className="stat-sub">
              {p?.projected_used == null ? "needs a day of the month"
                : p.projected_used > limit ? `at this month's rate, ${fmtInt(p.projected_used - limit)} over the limit`
                : "at this month's rate, within the limit"}
            </div>
          </div>
        </div>
      </section>

      {keys.length > 0 && (
        <section className="section">
          <div className="section-head">
            <h2 className="section-title">By key</h2>
            <div className="section-note">each key against its own cap</div>
          </div>
          <div className="rank">
            {keys.map((k) => <KeyRow key={k.name} k={k} elapsed={w.elapsed_pct} limit={limit} dayDate={dayDate} by={byReset} />)}
          </div>
          {!keys.some((k) => k.cap != null) && (
            <p className="rank-sub key-hint">
              No caps set yet. On the collector&apos;s machine, run <span className="mono">credits --elevenlabs-cap NAME=CREDITS</span> with
              each cap from the ElevenLabs keys page.
            </p>
          )}
        </section>
      )}

      <section className="section">
        <div className="section-head">
          <h2 className="section-title">The month against its pace</h2>
          <div className="section-note">point at any day</div>
        </div>
        <MonthLine c={c} />
      </section>

      <section className="section">
        <div className="section-head">
          <h2 className="section-title">Credits by day</h2>
          <div className="section-note">UTC days, as ElevenLabs counts them</div>
        </div>
        <Bars points={points} unit="tokens" legend={false} />
      </section>

      <p className="rank-sub quota-note">
        The figures are ElevenLabs' own: the collector on the machine that holds the API key asks
        for the subscription's count and the daily usage at most every 15 minutes, and the key never
        leaves that machine. A month runs from one reset to the next; the pace is an even month, and
        the projection carries the month's own rate, from the reset to the last reading, on to the
        next reset. Use by key comes from the same usage stats, by key name. ElevenLabs doesn&apos;t
        report a key&apos;s cap, so the caps are the ones set on the collector. A yearly plan is paid
        once a year but still refreshes its credits every month, on the day it started: the reset is
        that refresh, not the end of the plan. A month&apos;s limit also holds the credits the months
        before left unused. ElevenLabs doesn&apos;t tell the two apart, so the plan&apos;s own credits
        are a month&apos;s limit less what the month before left at its last reading, the largest
        such figure of the last four months; the rest is what was carried over.
      </p>
    </>
  );
}

/** One key's month: % of its cap, a meter with the month's tick, and where its rate lands (#99). Without a
 *  cap, the figure is its credits and the meter its part of the account's limit. */
function KeyRow({ k, elapsed, limit, dayDate, by }: { k: CreditKey; elapsed: number; limit: number; dayDate: (iso: string) => string; by: string }) {
  const capped = k.cap != null;
  const fill = capped ? Math.min(100, k.used_pct ?? 0) : Math.min(100, pct(k.used, Math.max(limit, 1)));
  const atCap = capped && k.used >= k.cap!;
  // a key that used anything never reads 0%, and one under 1% of the month says nothing of where it lands
  const small = (n: number) => k.used > 0 && n < 1;
  const pace = atCap ? " · at its cap"
    : k.runs_out_at ? ` · at this rate, reaches its cap ${dayDate(k.runs_out_at)}`
    : small(k.share_pct) ? ""
    : capped && k.projected_pct != null ? ` · at this rate, ${k.projected_pct.toFixed(0)}% of its cap ${by}`
    : !capped && k.projected_used != null ? ` · ≈ ${fmtInt(k.projected_used)} ${by}`
    : "";
  return (
    <div className="rank-row key-row">
      <div className="rank-name"><span className="mono">{k.name}</span></div>
      <div className={`rank-value${k.runs_out_at ? " over" : ""}`}>{!capped ? fmtInt(k.used) : small(k.used_pct ?? 0) ? "<1%" : `${(k.used_pct ?? 0).toFixed(0)}%`}</div>
      <div className="key-meter" role="img"
           aria-label={capped ? `${(k.used_pct ?? 0).toFixed(0)}% of its cap used, ${elapsed.toFixed(0)}% of the month gone`
             : `${fill.toFixed(0)}% of the account's credits`}>
        <i className={`key-fill${capped && (k.used_pct ?? 0) >= ALARM_PCT ? " alarm" : ""}`} style={{ width: `${fill}%` }} />
        {capped && <i className="key-now" style={{ left: `${elapsed}%` }} />}
      </div>
      <div className="rank-sub key-sub">
        {capped ? `${fmtInt(k.used)} of ${fmtInt(k.cap!)} credits` : `${fmtInt(k.used)} credit${k.used === 1 ? "" : "s"} · no cap set`}
        {!k.used ? " · not used this month"
          : ` · ${small(k.share_pct) ? "under 1%" : `${k.share_pct.toFixed(0)}%`} of the month's${pace}`}
      </div>
    </div>
  );
}

/* ── Prepaid: OpenRouter and OpenAI (#77) ─────────────────────────────────── */

const PREPAID_FILL: Record<PrepaidData["provider"], string> = {
  openrouter: "var(--h-openrouter)",
  openai: "var(--h-openai)",
};

function Prepaid({ provider, onMonth }: { provider: PrepaidData["provider"]; onMonth: (m: CreditsMonth | null) => void }) {
  const [c, setC] = useState<PrepaidData | null>(null);
  const [error, setError] = useState<string | null>(null);
  const load = useCallback(() => {
    api.prepaid(provider)
      .then((d) => { setC(d); setError(null); })
      .catch((e) => setError(String(e.message ?? e)));
  }, [provider]);
  useEffect(() => { onMonth(null); load(); const t = setInterval(load, 60_000); return () => clearInterval(t); }, [load, onMonth]);

  if (error) return <p className="err">The hub did not answer ({error}). Retrying every minute.</p>;
  if (!c) return <p className="empty">Reading the balance…</p>;
  if (!c.reading) {
    return (
      <div className="quota credits" style={{ ["--meter" as string]: PREPAID_FILL[provider] }}>
        {provider === "openrouter" ? (
          <p className="empty">
            No OpenRouter reading yet. On the machine that holds the key, run the collector
            with <span className="mono">credits --openrouter-env FILE</span> (a file
            holding <span className="mono">OPENROUTER_API_KEY=…</span>); <span className="mono">run</span> then reads
            the balance every 15 minutes.
          </p>
        ) : (
          <p className="empty">
            No OpenAI reading yet. OpenAI shows its spend only to an admin key: make one on
            platform.openai.com, under Settings → Organization → Admin keys, put it in a file
            as <span className="mono">OPENAI_ADMIN_KEY=…</span>, and run the collector
            with <span className="mono">credits --openai-env FILE</span>.
          </p>
        )}
        {provider === "openai" && <BalanceForm c={c} onSaved={setC} />}
      </div>
    );
  }
  return (
    <div className="quota credits" style={{ ["--meter" as string]: PREPAID_FILL[provider] }}>
      <Balance c={c} onSaved={setC} />
    </div>
  );
}

function Balance({ c, onSaved }: { c: PrepaidData; onSaved: (c: PrepaidData) => void }) {
  const tz = c.tz;
  const when = (iso: string) => new Date(iso).toLocaleString("en-GB", {
    timeZone: tz, weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
  const dayDate = (iso: string) => new Date(iso).toLocaleDateString("en-GB", { timeZone: tz, weekday: "short", day: "numeric", month: "short" });
  const sinceDay = (day: string) => new Date(`${day}T12:00:00Z`).toLocaleDateString("en-GB", { timeZone: "UTC", day: "numeric", month: "short" });
  const r = c.reading!;
  const s = c.spent;
  const left = c.left ?? null;
  const fill = PREPAID_FILL[c.provider];
  // the share gone, of what the account held after the last top-up (or where OpenRouter started over), else of
  // all that was bought (OpenRouter) or of the balance saved from the billing page (OpenAI)
  const whole = c.topped_up?.held ?? (c.provider === "openrouter" ? c.bought : c.balance_set?.usd) ?? null;
  const held = (t: NonNullable<PrepaidData["topped_up"]>) => <>left of the {fmtUsd(t.held)} held {t.from === "start"
    ? "when you started over" : "after the top-up"} {dayDate(`${t.day}T12:00:00Z`)} · {fmtUsd(t.spent)} spent since</>;
  const gone = whole && left !== null ? Math.max(0, Math.min(100, 100 * (1 - left / whole))) : null;
  const short = c.lasts_days != null && c.lasts_days < 7;
  const monthSpent = (c.days ?? []).reduce((a, d) => a + d.spent, 0);

  const points: BarPoint[] = (c.days ?? []).map((d) => ({
    key: d.day,
    label: String(Number(d.day.slice(8))),
    title: `${dayDate(`${d.day}T12:00:00Z`)}${d.current ? " (today, so far)" : ""}`,
    value: d.spent, tokens: 0, cost_eur: 0,
    note: !d.known ? "before the record starts" : `${pct(d.spent, Math.max(monthSpent, 1e-9)).toFixed(0)}% of the 30 days'`,
    fill: d.known ? fill : "var(--surface-2)",
  }));

  return (
    <>
      <section className="reading">
        <div className="reading-label">{c.label}, paid ahead · read {when(r.at)}</div>
        <div className="quota-figure">
          <span className={`quota-pct${left !== null && left <= 0 ? " over" : ""}`}>{left === null ? "—" : fmtUsd(left)}</span>
          <span className="quota-of">
            {c.provider === "openrouter"
              ? (left === null ? <>OpenRouter sent no balance</>
                : c.topped_up ? held(c.topped_up)
                : <>left of {fmtUsd(c.bought ?? 0)} bought · {fmtUsd(c.used ?? 0)} spent in all</>)
              : c.balance_set && c.topped_up
                ? held(c.topped_up)
              : c.balance_set
                ? <>left of the {fmtUsd(c.balance_set.usd)} on the billing page {dayDate(c.balance_set.at)} · {fmtUsd(c.spent_since_balance ?? 0)} spent since</>
                : <>no balance yet: type the one on the billing page below, and what OpenAI shows spent from then on comes off it</>}
          </span>
        </div>
        {gone !== null && (
          <div className="quota-meter" role="img" aria-label={`${gone.toFixed(0)}% spent`}>
            <i className={`quota-fill${gone >= ALARM_PCT ? " alarm" : ""}`} style={{ width: `${gone}%` }} />
          </div>
        )}
        <div className="reading-meta">
          {r.stale && <span className="pace-chip over">stale · read {when(r.at)}</span>}
          {c.lasts_days != null && (
            <span className={`pace-chip${short ? " over" : ""}`}>
              {left !== null && left <= 0 ? "used up" : `lasts ${c.lasts_days < 1 ? "under a day" : `about ${Math.round(c.lasts_days)} day${Math.round(c.lasts_days) === 1 ? "" : "s"}`}`}
            </span>
          )}
          {c.runs_out_at && left !== null && left > 0 && (
            <span className="rank-sub">at {fmtUsd(c.per_day ?? 0)} a day, used up around {dayDate(c.runs_out_at)}</span>
          )}
          {c.provider === "openrouter" && c.topped_up && (
            <span className="rank-sub">{fmtUsd(c.bought ?? 0)} bought, {fmtUsd(c.used ?? 0)} spent in all</span>
          )}
          {(c.balance_set?.added ?? []).map((x) => (
            <span key={x.at} className="rank-sub">{fmtUsd(x.usd)} added {dayDate(x.at)}</span>
          ))}
          <span className="rank-sub">read on <span className="mono">{r.machine}</span></span>
        </div>
      </section>

      {c.provider === "openai" && (c.balance_set ? <OpenAIActions c={c} onSaved={onSaved} /> : <BalanceForm c={c} onSaved={onSaved} />)}
      {c.provider === "openrouter" && left !== null && <OpenRouterActions c={c} onSaved={onSaved} />}

      <section className="section bare">
        <div className="rail lift">
          <div className="stat">
            <div className="stat-label">Today</div>
            <div className="stat-value">{s ? fmtUsd(s.today) : "—"}</div>
            <div className="stat-sub">UTC day, so far</div>
          </div>
          <div className="stat">
            <div className="stat-label">Last 7 days</div>
            <div className="stat-value">{s ? fmtUsd(s.week) : "—"}</div>
            <div className="stat-sub">{s && !s.week_complete ? `since ${sinceDay(s.since)}, when the record starts` : "today and the 6 before"}</div>
          </div>
          <div className="stat">
            <div className="stat-label">This month</div>
            <div className="stat-value">{s ? fmtUsd(s.month) : "—"}</div>
            <div className="stat-sub">{s && !s.month_complete ? `since ${sinceDay(s.since)}, when the record starts` : "from the 1st"}</div>
          </div>
          <div className="stat">
            <div className="stat-label">Per day</div>
            <div className="stat-value">{c.per_day != null ? fmtUsd(c.per_day) : "—"}</div>
            <div className="stat-sub">{c.per_day != null ? "over the last 7 days" : "needs a few hours of readings"}</div>
          </div>
        </div>
      </section>

      <section className="section">
        <div className="section-head">
          <h2 className="section-title">Spent by day</h2>
          <div className="section-note">the last 30 UTC days</div>
        </div>
        <Bars points={points} unit="money" legend={false} format={{ value: fmtUsd, tick: fmtUsdShort }} />
      </section>

      <p className="rank-sub quota-note">
        {c.provider === "openrouter"
          ? <>The figures are OpenRouter's own: the collector on the machine that holds an API key asks for what
              the account bought and used, all time, at most every 15 minutes. What was used since the reading
              before goes to that reading's day, so the days start with the first reading. The key never leaves
              that machine. A top-up shows by itself as a rise in what was bought: the bar measures from the
              last one, or from where you started over.</>
          : <>OpenAI has no API for the balance. The spend by day comes from its costs API, read with an admin key
              by the collector on the machine that holds it, at most every 15 minutes; it can lag a few hours.
              What is left is the balance you typed from the billing page, plus the credits added since, less
              what was spent since. No API tells Meterlex about a purchase: add it here.</>}
      </p>
    </>
  );
}

/** What to do after a purchase: add the credits bought, or start over from the billing page's balance (#91). */
function OpenAIActions({ c, onSaved }: { c: PrepaidData; onSaved: (c: PrepaidData) => void }) {
  const [open, setOpen] = useState<"add" | "again" | null>(null);
  const toggle = (which: "add" | "again") => setOpen(open === which ? null : which);
  return (
    <>
      <section className="section bare">
        <div className="actions">
          <button className="linkout" aria-expanded={open === "add"} onClick={() => toggle("add")}>
            <div><b>Add credits</b><span>just bought on the billing page</span></div>
          </button>
          <button className="linkout" aria-expanded={open === "again"} onClick={() => toggle("again")}>
            <div><b>Start over</b><span>from the balance the billing page shows</span></div>
          </button>
        </div>
      </section>
      {open === "add" && <AddCredits onSaved={onSaved} />}
      {open === "again" && <BalanceForm c={c} onSaved={onSaved} again />}
    </>
  );
}

/** OpenRouter reports its top-ups itself; Start over measures from what is left now instead (#93). */
function OpenRouterActions({ c, onSaved }: { c: PrepaidData; onSaved: (c: PrepaidData) => void }) {
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState<string | null>(null);
  const set = (start: boolean) => {
    setBusy(true);
    api.startOpenRouterOver(start)
      .then((d) => {
        onSaved(d);
        setNote(start ? "Started over: the bar measures from what is left now." : "Back to the last top-up.");
      })
      .catch((e) => setNote(`Not saved (${String(e.message ?? e)}).`))
      .finally(() => setBusy(false));
  };
  return (
    <>
      <section className="section bare">
        <div className="actions">
          <button className="linkout" aria-expanded={open} onClick={() => setOpen(!open)}>
            <div><b>Start over</b><span>measure from what is left now</span></div>
          </button>
        </div>
      </section>
      {open && (
        <section className="section">
          <div className="section-head">
            <h2 className="section-title">Start over from now</h2>
            <div className="section-note">top-ups show by themselves</div>
          </div>
          <p className="hint">
            The bar will measure what is spent from now out of the {fmtUsd(c.left ?? 0)} left. A top-up later starts
            it again by itself.
          </p>
          <div className="actions">
            <button className="linkout" disabled={busy} onClick={() => set(true)}><b>Start over now</b></button>
            {c.started && c.topped_up?.from === "start" && (
              <button className="linkout" disabled={busy} onClick={() => set(false)}><b>Undo</b></button>
            )}
          </div>
          {note && <p className="hint" style={{ marginTop: 10 }}>{note}</p>}
        </section>
      )}
    </>
  );
}

/** Credits bought, before tax, added to the balance as they are: no API tells Meterlex about a purchase. */
function AddCredits({ onSaved }: { onSaved: (c: PrepaidData) => void }) {
  const [value, setValue] = useState("");
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState<string | null>(null);
  const usd = parseFloat(value);
  const add = () => {
    setBusy(true);
    api.addOpenAICredits(usd)
      .then((d) => {
        onSaved(d);
        setValue("");
        setNote(`Added ${fmtUsd(usd)}. Today is the top-up day, and the bar starts again from it.`);
      })
      .catch((e) => setNote(`Not added (${String(e.message ?? e)}).`))
      .finally(() => setBusy(false));
  };
  return (
    <section className="section" data-draft={value ? "" : undefined}>
      <div className="section-head">
        <h2 className="section-title">Add credits bought</h2>
        <div className="section-note">Billing → Buy credits</div>
      </div>
      <div className="field">
        <label htmlFor="openai-add">
          Credits bought, in dollars <span className="hint">· before tax: a $24.00 invoice with 20% VAT is $20 of credits</span>
        </label>
        <input id="openai-add" type="number" inputMode="decimal" step="0.01" min="0" value={value}
               onChange={(e) => setValue(e.target.value)} />
      </div>
      <div className="actions">
        <button className="linkout" disabled={busy || !(usd > 0)} onClick={add}><b>Add</b></button>
      </div>
      {note && <p className="hint" style={{ marginTop: 10 }}>{note}</p>}
    </section>
  );
}

/** OpenAI's balance, typed from its billing page: there is no API for it. `again` starts over from it. */
function BalanceForm({ c, onSaved, again = false }: { c: PrepaidData; onSaved: (c: PrepaidData) => void; again?: boolean }) {
  const [value, setValue] = useState(c.balance_set ? c.balance_set.usd.toFixed(2) : "");
  const [topup, setTopup] = useState(c.balance_set?.topped_up ?? "");
  // What the form last held saved: anything else is a draft a pull to refresh must not drop.
  const [saved, setSaved] = useState({ value, topup });
  const draft = value !== saved.value || topup !== saved.topup;
  const today = new Date().toISOString().slice(0, 10);
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState<string | null>(null);
  const save = (usd: number | null) => {
    setBusy(true);
    api.setOpenAIBalance(usd, usd === null ? null : topup || null)
      .then((d) => {
        onSaved(d);
        setNote(usd === null ? "Cleared." : "Saved. Meterlex counts from here: what is spent from now on comes off it.");
        if (usd === null) { setValue(""); setTopup(""); setSaved({ value: "", topup: "" }); }
        else setSaved({ value, topup });
      })
      .catch((e) => setNote(`Not saved (${String(e.message ?? e)}).`))
      .finally(() => setBusy(false));
  };
  const usd = parseFloat(value);
  return (
    <section className="section" data-draft={draft ? "" : undefined}>
      <div className="section-head">
        <h2 className="section-title">{again ? "Start over from the billing page" : "Balance on the billing page"}</h2>
        <div className="section-note">platform.openai.com → Settings → Billing</div>
      </div>
      <div className="field">
        <label htmlFor="openai-balance">
          Credit balance now, in dollars <span className="hint">· {again
            ? "the starting point from now on; credits added before it are in it"
            : "after a top-up, add the credits instead"}</span>
        </label>
        <input id="openai-balance" type="number" inputMode="decimal" step="0.01" min="0" value={value}
               onChange={(e) => setValue(e.target.value)} />
      </div>
      <div className="field">
        <label htmlFor="openai-topup">
          Day of the last top-up <span className="hint">· Billing history; the bar measures from it</span>
        </label>
        <input id="openai-topup" type="date" max={today} value={topup} onChange={(e) => setTopup(e.target.value)} />
      </div>
      <div className="actions">
        <button className="linkout" disabled={busy || !(usd >= 0)} onClick={() => save(usd)}><b>Save</b></button>
        {c.balance_set && <button className="linkout" disabled={busy} onClick={() => save(null)}><b>Clear</b></button>}
      </div>
      {note && <p className="hint" style={{ marginTop: 10 }}>{note}</p>}
    </section>
  );
}
