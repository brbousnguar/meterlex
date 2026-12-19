import { useCallback, useEffect, useState } from "react";
import { api, type CreditKey, type Credits } from "../api";
import Bars, { type BarPoint } from "../components/Bars";
import MonthLine, { type MonthWords } from "../components/MonthLine";
import { fmtUsd, fmtUsdShort, pct } from "../lib";
import type { CreditsMonth } from "./Credits";
import { Meter } from "./Quota";

/* The Claude API credit (#109), beside the week and the 5-hour window. A Claude plan comes with a monthly
   credit in the Console org; the org's API calls spend it, and they stop when it runs out. The collector
   reads the Console's costs by day and workspace with an Admin key, the hub lays them against the credit's
   cycle, from one renewal to the next. Two things set it apart from the ElevenLabs month: the costs land
   hours late, so the figures end where they are complete (`as_of`), and the workspaces' limits run over
   the calendar month, whatever day the credit renews. Amounts come in micro-dollars. */

const ALARM_PCT = 90;
const usd = (micro: number) => fmtUsd(micro / 1e6);
const WORDS: MonthWords = {
  fmt: usd, soFar: "spent so far", limit: "the credit", thatDay: "spent that day",
  source: "% of the credit spent, from the Console's daily costs", read: "costs in to",
};

const left = (days: number) => {
  const h = Math.max(0, Math.round(days * 24));
  return h >= 24 ? `${Math.floor(h / 24)}d ${h % 24}h` : `${h}h`;
};

export default function ApiCredit({ onCycle }: { onCycle: (m: CreditsMonth | null) => void }) {
  const [c, setC] = useState<Credits | null>(null);
  const [error, setError] = useState<string | null>(null);
  const load = useCallback(() => {
    api.credits("anthropic")
      .then((d) => { setC(d); setError(null); onCycle(d.window ? { start: d.window.start, reset: d.window.reset, tz: d.tz } : null); })
      .catch((e) => setError(String(e.message ?? e)));
  }, [onCycle]);
  useEffect(() => { load(); const t = setInterval(load, 60_000); return () => clearInterval(t); }, [load]);

  if (error) return <p className="err">The hub did not answer ({error}). Retrying every minute.</p>;
  if (!c) return <p className="empty">Reading the Claude API credit…</p>;
  if (!c.reading || !c.window) {
    return (
      <div className="quota api-credit">
        <p className="empty">
          No Claude API reading yet. The Console gives its costs only to an Admin API key: on the machine that is to hold
          it, run <span className="mono">credits --anthropic-ask</span> and paste one (Console → Settings → Admin
          keys). The collector then sends the spend every 15 minutes.
        </p>
      </div>
    );
  }
  return <div className="quota api-credit"><Cycle c={c} /></div>;
}

function Cycle({ c }: { c: Credits }) {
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
  const asOf = r.as_of ?? null;
  const lagH = asOf ? Math.max(0, Math.round((Date.parse(c.now) - Date.parse(asOf)) / 3_600_000)) : null;
  const tickPct = p?.at_pct ?? w.elapsed_pct;
  const tone = p?.status === "ahead" ? "over" : p?.status === "behind" ? "under" : undefined;
  const early = p?.runs_out_at ? (Date.parse(w.reset) - Date.parse(p.runs_out_at)) / 86_400_000 : null;
  const cycleUsed = (c.days ?? []).reduce((a, d) => a + d.used, 0);
  const keys = c.keys ?? [];
  const kw = c.keys_window ?? null;
  const monthName = kw ? new Date(kw.start).toLocaleDateString("en-GB", { timeZone: "UTC", month: "long" }) : "this month";
  const firstOut = keys.filter((k) => k.runs_out_at).sort((a, b) => Date.parse(a.runs_out_at!) - Date.parse(b.runs_out_at!))[0];

  const points: BarPoint[] = (c.days ?? []).map((d) => {
    const at = `${d.day}T12:00:00Z`;
    return {
      key: d.day,
      label: String(Number(d.day.slice(8))),
      title: `${dayDate(at)}${d.current ? " (today, so far)" : ""}`,
      value: d.used / 1e6, tokens: 0, cost_eur: 0,
      note: `${usd(d.used)} · ${pct(d.used, Math.max(cycleUsed, 1)).toFixed(0)}% of this credit's spend`,
      fill: d.future ? "var(--surface-2)" : "var(--h-claude)",
    };
  });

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
                <li><i className="k-used" />spent, {usd(used)}</li>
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
          {r.stale && <span className="pace-chip over">stale · read {when(r.at)}</span>}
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
              {used !== null && used >= limit ? "used up: API calls stop until the renewal"
                : `at this rate, used up ${dayDate(p.runs_out_at)}`}
              {used !== null && used < limit && (early >= 1 ? `, ${left(early)} before the renewal` : ", just before the renewal")}
            </span>
          ) : p?.projected_pct != null && (
            <span className="rank-sub">at this rate, {p.projected_pct.toFixed(0)}% by the renewal</span>
          )}
          <span className="rank-sub">
            {asOf ? <>costs in to {when(asOf)}{lagH != null && lagH >= 1 ? `, ${lagH}h behind` : ""} · </> : null}
            read {when(r.at)} on <span className="mono">{r.machine}</span>
          </span>
        </div>
      </section>

      <section className="section bare">
        <div className="rail lift">
          <div className="stat">
            <div className="stat-label">Spent</div>
            <div className="stat-value">{used === null ? "—" : usd(used)}</div>
            <div className="stat-sub">{limit ? `of ${usd(limit)}, since ${dayDate(w.start)}` : `since ${dayDate(w.start)}`}</div>
          </div>
          <div className="stat">
            <div className="stat-label">Left</div>
            <div className={`stat-value${c.left === 0 ? " over" : ""}`}>{c.left == null ? "—" : usd(c.left)}</div>
            <div className="stat-sub">
              {c.per_day_to_reset != null ? `${usd(c.per_day_to_reset)} a day lasts to ${renewal}` : limit ? `until ${renewal}` : "set the credit to see it"}
            </div>
          </div>
          <div className="stat">
            <div className="stat-label">Per day</div>
            <div className="stat-value">{p?.per_day != null ? usd(p.per_day) : "—"}</div>
            <div className="stat-sub">this credit · last 7 days {usd(c.recent_per_day ?? 0)}</div>
          </div>
          <div className="stat">
            <div className="stat-label">By the renewal</div>
            <div className={`stat-value${p?.projected_used != null && limit && p.projected_used > limit ? " over" : ""}`}>
              {p?.projected_used != null ? `≈ ${usd(p.projected_used)}` : "—"}
            </div>
            <div className="stat-sub">
              {p?.projected_used == null ? (limit ? "needs a day of costs" : "set the credit to see it")
                : p.projected_used > limit ? `at this rate, ${usd(p.projected_used - limit)} more than the credit`
                : "at this rate, within the credit"}
            </div>
          </div>
        </div>
      </section>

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
        {limit ? <MonthLine c={c} words={WORDS} /> : <p className="rank-sub">Set the credit on the collector to see it against an even month.</p>}
      </section>

      <section className="section">
        <div className="section-head">
          <h2 className="section-title">Spent by day</h2>
          <div className="section-note">UTC days, as the Console counts them</div>
        </div>
        <Bars points={points} unit="money" legend={false} format={{ value: fmtUsd, tick: fmtUsdShort }} />
      </section>

      <p className="rank-sub quota-note">
        The figures are the Console&apos;s own: the collector on the machine that holds an Admin key asks the
        Console&apos;s cost API, and the key never leaves that machine, for the org&apos;s spend by UTC day and workspace, at most every 15
        minutes. Costs land 4 to 24 hours after the calls, so the figures end where the Console says they are
        complete, and the pace and the rate are measured there. They are the costs after discounts, before the
        credit takes them. The Console doesn&apos;t report the credit, the day it renews or a workspace&apos;s
        limit, so those are set on the collector. The credit runs from one renewal to the next; the workspace
        limits run over the calendar month, UTC, and reset on the 1st.
      </p>
    </>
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
    : !capped && k.projected_used != null ? ` · ≈ ${usd(k.projected_used)} by the 1st`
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
