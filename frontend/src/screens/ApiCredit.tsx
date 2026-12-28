import { useCallback, useEffect, useState, type MutableRefObject, type ReactNode } from "react";
import { api, type CreditAgent, type CreditKey, type Credits } from "../api";
import Bars, { type BarPoint } from "../components/Bars";
import ReadBalance, { useConsoleRead } from "../components/ConsoleRead";
import MonthLine, { type MonthWords } from "../components/MonthLine";
import { fmtUsd, fmtUsdShort, pct } from "../lib";
import type { CreditsMonth } from "./Credits";
import { Meter } from "./Quota";

/* The Claude API credit (#109), beside the week and the 5-hour window. A Claude plan comes with a monthly
   credit in the Console org; the org's API calls spend it, and they stop when it runs out. The collector
   reads the Console's costs by day and workspace with an Admin key, the hub lays them against the credit's
   cycle, from one renewal to the next. Two things set it apart from the ElevenLabs month: the costs land
   hours late, so the figures end where they are complete (`as_of`), and the workspaces' limits run over
   the calendar month, whatever day the credit renews. Amounts come in micro-dollars.

   Without an Admin key (#115: an individual Console org can't make one) the same view stands on the balance
   he types from the Console's billing page (`c.balance`). The hub follows the credit between balances with
   what the agents' replies cost, so the figures run to now, exact at each balance and an estimate elsewhere,
   and the workspaces give way to the agents, then to the apps that report their own calls (#119). Where the hub can open that page itself (#117), its button comes
   first, and typing is the other way in. */

const ALARM_PCT = 90;
const usd = (micro: number) => fmtUsd(micro / 1e6);
const WORDS: MonthWords = {
  fmt: usd, soFar: "spent so far", limit: "the credit", thatDay: "spent that day",
  source: "% of the credit spent, from the Console's daily costs", read: "costs in to",
};
const BALANCE_WORDS: MonthWords = {
  fmt: usd, soFar: "spent so far", limit: "the credit", thatDay: "spent that day",
  source: "% of the credit spent, drawn through the balances", read: "estimated at",
};
const BILLING = "https://platform.claude.com/spending/billing";

const left = (days: number) => {
  const h = Math.max(0, Math.round(days * 24));
  return h >= 24 ? `${Math.floor(h / 24)}d ${h % 24}h` : `${h}h`;
};

export default function ApiCredit({ onCycle, refresh }: {
  onCycle: (m: CreditsMonth | null) => void;
  /** what the header's refresh and the phone's pull run while this view is open: null, the page reloads */
  refresh: MutableRefObject<(() => Promise<unknown>) | null>;
}) {
  const [c, setC] = useState<Credits | null>(null);
  const [error, setError] = useState<string | null>(null);
  const take = useCallback((d: Credits) => {
    setC(d);
    setError(null);
    onCycle(d.window ? { start: d.window.start, reset: d.window.reset, tz: d.tz } : null);
  }, [onCycle]);
  const figures = useCallback(() => api.credits("anthropic").then(take), [take]);
  const load = useCallback(() => { figures().catch((e) => setError(String(e.message ?? e))); }, [figures]);
  const page = useConsoleRead(figures);
  // the Console's own costs (an Admin key) come in by themselves: there is no balance to read then
  const reads = !!page.read?.available && !!c && (!c.reading || !!c.balance);
  const { start } = page;
  useEffect(() => {
    refresh.current = reads ? start : null;
    return () => { refresh.current = null; };
  }, [refresh, reads, start]);
  useEffect(() => { load(); const t = setInterval(load, 60_000); return () => clearInterval(t); }, [load]);

  if (error) return <p className="err">The hub did not answer ({error}). Retrying every minute.</p>;
  if (!c) return <p className="empty">Reading the Claude API credit…</p>;
  const form = <BalanceForm c={c} onSaved={take} />;
  const reader = reads && page.read
    ? <ReadBalance {...page} read={page.read} left={c.balance ? usd(c.balance.left) : null}>{form}</ReadBalance> : null;
  if (!c.reading || !c.window) {
    return (
      <div className="quota api-credit">
        <p className="empty">{reader ? "Read" : "Type"} the balance the Console shows, and Meterlex follows the credit from there.</p>
        {reader ?? form}
        <p className="rank-sub quota-note">
          An org that can make an Admin API key doesn&apos;t need this: run <span className="mono">credits --anthropic-ask</span> on
          the machine that is to hold the key, and the collector sends the Console&apos;s own costs every 15 minutes.
        </p>
      </div>
    );
  }
  return <div className="quota api-credit"><Cycle c={c} onSaved={take} reader={reader} /></div>;
}

function Cycle({ c, onSaved, reader }: { c: Credits; onSaved: (c: Credits) => void; reader: ReactNode }) {
  const tz = c.tz;
  const when = (iso: string) => new Date(iso).toLocaleString("en-GB", {
    timeZone: tz, weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
  const dayDate = (iso: string) => new Date(iso).toLocaleDateString("en-GB", { timeZone: tz, weekday: "short", day: "numeric", month: "short" });
  const hhmm = (iso: string) => new Date(iso).toLocaleTimeString("en-GB", { timeZone: tz, hour: "2-digit", minute: "2-digit" });
  const w = c.window!;
  const r = c.reading!;
  const p = c.pace ?? null;
  const used = c.used ?? null;
  const limit = c.limit ?? 0;
  const renewal = dayDate(w.reset);
  // the costs land hours late: the figures, the pace and the rate end where they are complete
  const b = c.balance ?? null;                     // typed balances in place of the Console's costs (#115)
  const asOf = b ? null : r.as_of ?? null;
  const lagH = asOf ? Math.max(0, Math.round((Date.parse(c.now) - Date.parse(asOf)) / 3_600_000)) : null;
  const tickPct = p?.at_pct ?? w.elapsed_pct;
  const tone = p?.status === "ahead" ? "over" : p?.status === "behind" ? "under" : undefined;
  const early = p?.runs_out_at ? (Date.parse(w.reset) - Date.parse(p.runs_out_at)) / 86_400_000 : null;
  const cycleUsed = (c.days ?? []).reduce((a, d) => a + d.used, 0);
  const keys = c.keys ?? [];
  const kw = c.keys_window ?? null;
  const monthName = kw ? new Date(kw.start).toLocaleDateString("en-GB", { timeZone: "UTC", month: "long" }) : "this month";
  const firstOut = keys.filter((k) => k.runs_out_at).sort((a, b) => Date.parse(a.runs_out_at!) - Date.parse(b.runs_out_at!))[0];

  // an agent that took a few cents once is named, not given a bar of nothing
  const agents = (c.agents ?? []).filter((a) => a.share_pct >= 0.1);
  const few = (c.agents ?? []).filter((a) => a.share_pct < 0.1);
  // the apps spend little each: every one that called is listed, so none hides behind "a few more"
  const apps = c.apps ?? [];
  const appsFrom = c.apps_from && c.apps_from > (b?.counts_from ?? "") ? c.apps_from : b?.counts_from ?? w.start;
  const counted = (n: number, one: string) => `${n} ${one}${n === 1 ? "" : "s"}`;
  const points: BarPoint[] = (c.days ?? []).map((d) => {
    const at = `${d.day}T12:00:00Z`;
    if (b) {
      const inApps = d.apps ?? [];
      const who = [...(d.agents ?? []), ...inApps].sort((x, y) => y.used - x.used);
      const all = who.reduce((a, x) => a + x.used, 0);
      return {
        key: d.day,
        label: String(Number(d.day.slice(8))),
        title: `${dayDate(at)}${d.current ? " (today, so far)" : ""}`,
        value: all / 1e6, tokens: 0, cost_eur: 0,
        note: `${counted(who.length - inApps.length, "agent")}${inApps.length ? `, ${counted(inApps.length, "app")}` : ""} · ≈ ${usd(d.used)} left the credit in all`,
        models: who.map((x) => ({ key: x.name, label: x.name, value: x.used / 1e6 })),
        fill: d.future ? "var(--surface-2)" : "var(--h-claude)",
      };
    }
    return {
      key: d.day,
      label: String(Number(d.day.slice(8))),
      title: `${dayDate(at)}${d.current ? " (today, so far)" : ""}`,
      value: d.used / 1e6, tokens: 0, cost_eur: 0,
      note: `${usd(d.used)} · ${pct(d.used, Math.max(cycleUsed, 1)).toFixed(0)}% of this credit's spend`,
      fill: d.future ? "var(--surface-2)" : "var(--h-claude)",
    };
  });
  // The figures the bars show, in words: nobody has to point at a bar to read them. Today isn't over,
  // so it is left out of the highest and the lowest.
  const whole = points.filter((x, i) => x.value > 0 && !c.days?.[i].current);
  const most = whole.length ? whole.reduce((m, x) => (x.value > m.value ? x : m)) : null;
  const least = whole.length ? whole.reduce((m, x) => (x.value < m.value ? x : m)) : null;

  return (
    <>
      <section className="reading">
        <div className="reading-label">
          Claude API credit, Console org · renews {renewal} · {left(w.days_left)} left
        </div>
        <div className="quota-figure">
          {limit ? (
            <>
              <span className="quota-pct">{c.used_pct == null ? "—" : `${c.used_pct.toFixed(0)}%`}</span>
              <span className="quota-of">
                {used === null ? <>the credit renewed after the last reading · the next one comes within 15 minutes</>
                  : <>of the {usd(limit)} credit spent · {w.elapsed_pct.toFixed(0)}% of its month gone</>}
              </span>
            </>
          ) : (
            <>
              <span className="quota-pct">{used == null ? "—" : usd(used)}</span>
              <span className="quota-of">spent since {dayDate(w.start)} · no credit set on the collector yet</span>
            </>
          )}
        </div>
        {limit > 0 && (
          <>
            <Meter used={c.used_pct ?? null} elapsed={tickPct} projected={p?.projected_pct ?? null}
                   anchored={used !== null} live span="credit's month" alarm={(c.used_pct ?? 0) >= ALARM_PCT}
                   tick={asOf ? hhmm(asOf) : "now"} />
            {used !== null && (
              <ul className="meter-legend" aria-label="What the bar shows">
                <li><i className="k-used" />spent, {b?.since ? "≈ " : ""}{usd(used)}</li>
                {p?.projected_pct != null && p.projected_pct > (c.used_pct ?? 0) && (
                  <li><i className="k-proj" />where the credit lands at this rate, {Math.min(100, p.projected_pct).toFixed(0)}%</li>
                )}
                <li><i className="k-now" />{asOf ? `${hhmm(asOf)}, where the costs end` : "now"}: an even month would have spent {tickPct.toFixed(0)}%</li>
                <li>the full bar: the {usd(limit)} credit</li>
              </ul>
            )}
          </>
        )}
        <div className="reading-meta">
          {r.stale && <span className="pace-chip over">{b ? `balance from ${dayDate(b.at)}: read it again` : `stale · read ${when(r.at)}`}</span>}
          {p && (
            <span className={`pace-chip${tone ? ` ${tone}` : ""}`}>
              {p.status === "on" ? "on an even month's pace" : `${Math.abs(p.delta_pts).toFixed(0)} pts ${p.status === "ahead" ? "above" : "under"} an even month`}
            </span>
          )}
          {firstOut && (
            <span className="pace-chip over">
              {firstOut.name} {firstOut.cap != null && firstOut.used >= firstOut.cap ? "is at its limit" : `reaches its limit ${dayDate(firstOut.runs_out_at!)}`}
            </span>
          )}
          {p?.runs_out_at && early !== null ? (
            <span className="rank-sub">
              {used !== null && used >= limit ? (b?.since ? "used up by this estimate: read the balance again" : "used up: API calls stop until the renewal")
                : `at this rate, used up ${dayDate(p.runs_out_at)}`}
              {used !== null && used < limit && (early >= 1 ? `, ${left(early)} before the renewal` : ", just before the renewal")}
            </span>
          ) : p?.projected_pct != null && (
            <span className="rank-sub">at this rate, {p.projected_pct.toFixed(0)}% by the renewal</span>
          )}
          <span className="rank-sub">
            {b ? <>{b.this_cycle ? "balance" : "last balance, before the renewal,"} {usd(b.left)} read {when(b.at)}{b.since ? ` · ≈ ${usd(b.since)} spent since` : ""}</> : <>
              {asOf ? <>costs in to {when(asOf)}{lagH != null && lagH >= 1 ? `, ${lagH}h behind` : ""} · </> : null}
              read {when(r.at)} on <span className="mono">{r.machine}</span>
            </>}
          </span>
        </div>
      </section>

      {reader}

      <section className="section bare">
        <div className="rail lift">
          <div className="stat">
            <div className="stat-label">Spent</div>
            <div className="stat-value">{used === null ? "—" : `${b?.since ? "≈ " : ""}${usd(used)}`}</div>
            <div className="stat-sub">{limit ? `of ${usd(limit)}, since ${dayDate(w.start)}` : `since ${dayDate(w.start)}`}</div>
          </div>
          <div className="stat">
            <div className="stat-label">Left</div>
            <div className={`stat-value${c.left === 0 ? " over" : ""}`}>{c.left == null ? "—" : `${b?.since ? "≈ " : ""}${usd(c.left)}`}</div>
            <div className="stat-sub">
              {c.per_day_to_reset != null ? `${usd(c.per_day_to_reset)} a day lasts to ${renewal}` : limit ? `until ${renewal}` : "set the credit to see it"}
            </div>
          </div>
          <div className="stat">
            <div className="stat-label">Per day</div>
            <div className="stat-value">{p?.per_day != null ? usd(p.per_day) : "—"}</div>
            <div className="stat-sub">
              {!b ? <>this credit · last 7 days {usd(c.recent_per_day ?? 0)}</>
                : c.rate_days == null ? "needs a day of spending" : `over the last ${c.rate_days >= 6.95 ? 7 : c.rate_days.toFixed(1)} days`}
            </div>
          </div>
          <div className="stat">
            <div className="stat-label">By the renewal</div>
            <div className={`stat-value${p?.projected_used != null && limit && p.projected_used > limit ? " over" : ""}`}>
              {p?.projected_used != null ? `≈ ${usd(p.projected_used)}` : "—"}
            </div>
            <div className="stat-sub">
              {p?.projected_used == null ? (limit ? "needs a day of costs" : "set the credit to see it")
                : p.projected_used > limit ? `at this rate, ${usd(p.projected_used - limit)} more than the credit`
                : "at this rate, within the credit"}
            </div>
          </div>
        </div>
      </section>

      {b && !reader && <TypeBalance c={c} onSaved={onSaved} />}

      {b && (
        <section className="section">
          <div className="section-head">
            <h2 className="section-title">By agent</h2>
            <div className="section-note">since {dayDate(b.counts_from)}, what their replies cost at API prices</div>
          </div>
          {agents.length || few.length || apps.length ? (
            <div className="rank">
              {agents.map((a) => <AgentRow key={a.name} a={a} />)}
              {few.length > 0 && (
                <SpendRow name={few.length === 1 ? <span className="mono">{few[0].name}</span> : `${few.length} more agents`}
                          used={few.reduce((n, a) => n + a.used, 0)} share={few.reduce((n, a) => n + a.share_pct, 0)}
                          sub={few.length === 1 ? "a few cents" : few.map((a) => a.name).join(", ")} />
              )}
              {apps.length > 0 && used ? (
                <SpendRow name="Apps" used={c.apps_used ?? 0} share={(100 * (c.apps_used ?? 0)) / used}
                          sub={`${counted(apps.length, "app")}, each one below`} />
              ) : null}
              {!!c.other_used && used ? (
                <SpendRow rest name="Everything else" used={c.other_used} share={(100 * c.other_used) / used}
                          sub={!apps.length ? "apps, other keys, and agent calls OpenClaw doesn't record"
                            : appsFrom > b.counts_from ? `apps before ${dayDate(appsFrom)}, other keys, and agent calls OpenClaw doesn't record`
                            : "other keys, and agent calls OpenClaw doesn't record"} />
              ) : null}
            </div>
          ) : <p className="rank-sub">No agent&apos;s reply on this credit yet.</p>}
          {c.agents_to && <p className="rank-sub key-hint">Last reply counted {when(c.agents_to)}.</p>}
        </section>
      )}

      {b && apps.length > 0 && (
        <section className="section">
          <div className="section-head">
            <h2 className="section-title">By app</h2>
            <div className="section-note">since {dayDate(appsFrom)}, what each app&apos;s own calls cost</div>
          </div>
          <div className="rank">
            {apps.map((a) => <AppRow key={a.name} a={a} all={c.apps_used ?? 0} />)}
          </div>
        </section>
      )}

      {kw && (
        <section className="section">
          <div className="section-head">
            <h2 className="section-title">By workspace</h2>
            <div className="section-note">{monthName}, each against its spend limit · limits reset on the 1st, UTC</div>
          </div>
          {keys.length ? (
            <div className="rank">
              {keys.map((k) => <WorkspaceRow key={k.name} k={k} elapsed={kw.elapsed_pct} dayDate={dayDate} />)}
            </div>
          ) : <p className="rank-sub">No workspace spent anything in {monthName} yet.</p>}
          {keys.length > 0 && !keys.some((k) => k.cap != null) && (
            <p className="rank-sub key-hint">
              No limits set yet. On the collector&apos;s machine, run <span className="mono">credits --anthropic-cap WORKSPACE=USD</span> with
              each limit from the Console&apos;s Limits page.
            </p>
          )}
        </section>
      )}

      <section className="section">
        <div className="section-head">
          <h2 className="section-title">The credit against its pace</h2>
          <div className="section-note">{dayDate(w.start)} → {renewal} · point at any day</div>
        </div>
        {limit ? <MonthLine c={c} words={b ? BALANCE_WORDS : WORDS} /> : <p className="rank-sub">Set the credit on the collector to see it against an even month.</p>}
      </section>

      <section className="section">
        <div className="section-head">
          <h2 className="section-title">{!b ? "Spent by day" : apps.length ? "Agents and apps by day" : "The agents by day"}</h2>
          <div className="section-note">{b ? `UTC days, what their ${apps.length ? "calls" : "replies"} cost` : "UTC days, as the Console counts them"}</div>
        </div>
        <Bars points={points} unit="money" legend={false} format={{ value: fmtUsd, tick: fmtUsdShort }} />
        {most && least && (
          <p className="rank-sub key-hint">
            {fmtUsd(points.reduce((n, x) => n + x.value, 0))} in all · most {fmtUsd(most.value)} on {most.title}
            {least !== most && <> · least {fmtUsd(least.value)} on {least.title}</>}
          </p>
        )}
      </section>

      {b ? (
        <p className="rank-sub quota-note">
          The credit is exact at each balance typed from the Console&apos;s billing page, and an estimate since the last
          one: what the agents&apos; replies cost{b.raised_pct > 0 ? `, raised by ${b.raised_pct}%, because the credit went down by that much more than the replies cost up to that balance`
            : b.raised_pct < 0 ? `, lowered by ${-b.raised_pct}%, because the credit went down by that much less than the replies cost up to that balance`
            : ". The balances don't say yet how much the replies miss, so it can be low"}.
          Typing a new balance corrects it. The agents&apos; own figures come from OpenClaw&apos;s record of each reply{apps.length > 0 && <>, the
          apps&apos; from what Claude Code reports for each call</>}.
        </p>
      ) : <p className="rank-sub quota-note">
        The figures are the Console&apos;s own: the collector on the machine that holds an Admin key asks the
        Console&apos;s cost API, and the key never leaves that machine, for the org&apos;s spend by UTC day and workspace, at most every 15
        minutes. Costs land 4 to 24 hours after the calls, so the figures end where the Console says they are
        complete, and the pace and the rate are measured there. They are the costs after discounts, before the
        credit takes them. The Console doesn&apos;t report the credit, the day it renews or a workspace&apos;s
        limit, so those are set on the collector. The credit runs from one renewal to the next; the workspace
        limits run over the calendar month, UTC, and reset on the 1st.
      </p>}
    </>
  );
}

/** One agent's part of the credit. */
function AgentRow({ a }: { a: CreditAgent }) {
  return <SpendRow name={<span className="mono">{a.name}</span>} used={a.used} share={a.share_pct}
                   sub={`${a.replies} ${a.replies === 1 ? "reply" : "replies"} · ${a.week ? usd(a.week) : "nothing"} in the last 7 days`} />;
}

/** One app's part of what the apps spent: of the whole credit, each would be a bar of nothing. */
function AppRow({ a, all }: { a: CreditAgent; all: number }) {
  return <SpendRow name={<span className="mono">{a.name}</span>} used={a.used} share={all ? (100 * a.used) / all : 0} of="the apps' spend"
                   sub={`${a.replies} ${a.replies === 1 ? "call" : "calls"} · ${a.week === a.used ? "all" : a.week ? usd(a.week) : "none"} in the last 7 days`} />;
}

/** `rest`: what is no agent's, in grey. `of`: what the share is a part of. */
function SpendRow({ name, used, share, sub, rest = false, of = "the credit spent" }: {
  name: ReactNode; used: number; share: number; sub: string; rest?: boolean; of?: string;
}) {
  const part = share < 1 ? "under 1%" : `${share.toFixed(0)}%`;
  return (
    <div className="rank-row key-row">
      <div className="rank-name">{name}</div>
      <div className="rank-value">{usd(used)}</div>
      <div className="key-meter" role="img" aria-label={`${part} of ${of}`}>
        <i className={`key-fill${rest ? " rest" : ""}`} style={{ width: `${Math.min(100, share)}%` }} />
      </div>
      <div className="rank-sub key-sub">{part} of {of} · {sub}</div>
    </div>
  );
}

/** The button that opens the form once there is a balance to start from. */
function TypeBalance({ c, onSaved }: { c: Credits; onSaved: (c: Credits) => void }) {
  const [open, setOpen] = useState(false);
  return (
    <>
      <section className="section bare">
        <div className="actions">
          <button className="linkout" aria-expanded={open} onClick={() => setOpen(!open)}>
            <div><b>Type a new balance</b><span>the one the Console shows now</span></div>
          </button>
        </div>
      </section>
      {open && <BalanceForm c={c} onSaved={onSaved} />}
    </>
  );
}

/** The time in an ISO instant, as a datetime-local input holds it: this browser's own time. */
const localInput = (iso: string) => {
  const d = new Date(iso);
  return new Date(d.getTime() - d.getTimezoneOffset() * 60_000).toISOString().slice(0, 16);
};

/** The credit left, typed from the Console's billing page (#115). The whole credit and its renewal are asked
 *  with the first one, and can be changed with any other. */
function BalanceForm({ c, onSaved }: { c: Credits; onSaved: (c: Credits) => void }) {
  const known = c.limit && c.window ? { credit: String(c.limit / 1e6), renews: localInput(c.window.reset) } : { credit: "", renews: "" };
  const [value, setValue] = useState("");
  const [credit, setCredit] = useState(known.credit);
  const [renews, setRenews] = useState(known.renews);
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState<string | null>(null);
  const changed = credit !== known.credit || renews !== known.renews;
  const left = parseFloat(value), whole = parseFloat(credit);
  const save = (usdLeft: number | null) => {
    setBusy(true);
    api.setClaudeBalance(usdLeft, usdLeft !== null && changed ? { credit: whole, renews_at: new Date(renews).toISOString() } : undefined)
      .then((d) => { onSaved(d); setValue(""); setNote(usdLeft === null ? "Undone." : "Saved."); })
      .catch((e) => setNote(`Not saved (${String(e.message ?? e)}).`))
      .finally(() => setBusy(false));
  };
  return (
    <section className="section" data-draft={value || changed ? "" : undefined}>
      <div className="section-head">
        <h2 className="section-title">Balance on the billing page</h2>
        <div className="section-note"><a href={BILLING} target="_blank" rel="noopener noreferrer">platform.claude.com → Billing</a></div>
      </div>
      <div className="field">
        <label htmlFor="claude-balance">Credit left now, in dollars</label>
        <input id="claude-balance" type="number" inputMode="decimal" step="0.01" min="0" value={value}
               onChange={(e) => setValue(e.target.value)} />
      </div>
      <div className="field">
        <label htmlFor="claude-credit">The whole credit, in dollars</label>
        <input id="claude-credit" type="number" inputMode="decimal" step="0.01" min="0" value={credit}
               onChange={(e) => setCredit(e.target.value)} />
      </div>
      <div className="field">
        <label htmlFor="claude-renews">Next renewal</label>
        <input id="claude-renews" type="datetime-local" value={renews} onChange={(e) => setRenews(e.target.value)} />
      </div>
      <div className="actions">
        <button className="linkout" disabled={busy || !(left >= 0) || !(whole > 0) || !renews} onClick={() => save(left)}><b>Save</b></button>
        {c.balance && (
          <button className="linkout" disabled={busy} onClick={() => save(null)}>
            <b>Undo the last one, {usd(c.balance.left)}</b>
          </button>
        )}
      </div>
      {note && <p className="hint" style={{ marginTop: 10 }}>{note}</p>}
    </section>
  );
}

/** One workspace's month against its spend limit: % of the limit, a meter with the month's tick, and where its
 *  rate lands. Without a limit, its spend and its part of the month's. */
function WorkspaceRow({ k, elapsed, dayDate }: { k: CreditKey; elapsed: number; dayDate: (iso: string) => string }) {
  const capped = k.cap != null;
  const fill = capped ? Math.min(100, k.used_pct ?? 0) : Math.min(100, k.share_pct);
  const atCap = capped && k.used >= k.cap!;
  const small = (n: number) => k.used > 0 && n < 1;
  const pace = atCap ? " · at its limit"
    : k.runs_out_at ? ` · at this rate, reaches its limit ${dayDate(k.runs_out_at)}`
    : small(k.share_pct) ? ""
    : capped && k.projected_pct != null ? ` · at this rate, ${k.projected_pct.toFixed(0)}% of its limit by the 1st`
    : !capped && k.projected_used != null ? ` · ≈ ${usd(k.projected_used)} by the 1st`
    : "";
  return (
    <div className="rank-row key-row">
      <div className="rank-name"><span className="mono">{k.name}</span></div>
      <div className={`rank-value${k.runs_out_at ? " over" : ""}`}>{!capped ? usd(k.used) : small(k.used_pct ?? 0) ? "<1%" : `${(k.used_pct ?? 0).toFixed(0)}%`}</div>
      <div className="key-meter" role="img"
           aria-label={capped ? `${(k.used_pct ?? 0).toFixed(0)}% of its limit spent, ${elapsed.toFixed(0)}% of the month gone`
             : `${fill.toFixed(0)}% of the month's spend`}>
        <i className={`key-fill${capped && (k.used_pct ?? 0) >= ALARM_PCT ? " alarm" : ""}`} style={{ width: `${fill}%` }} />
        {capped && <i className="key-now" style={{ left: `${elapsed}%` }} />}
      </div>
      <div className="rank-sub key-sub">
        {capped ? `${usd(k.used)} of ${usd(k.cap!)}` : `${usd(k.used)} · no limit set`}
        {!k.used ? " · nothing spent this month"
          : ` · ${small(k.share_pct) ? "under 1%" : `${k.share_pct.toFixed(0)}%`} of the month's spend${pace}`}
      </div>
    </div>
  );
}
