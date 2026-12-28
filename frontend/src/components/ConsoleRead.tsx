import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import { api, type ConsoleRead } from "../api";

/* Reading the Claude API credit off the Console's billing page (#117). The hub asks, a script on its machine
   opens the page in a browser signed in there, and this follows it, a second at a time, until the balance is
   in. It takes 10 to 20 seconds, so it says where it is and can be stopped. It only ever starts from a press:
   the button here, the refresh in the header, or a pull on the phone. */

const going = (r: ConsoleRead | null) => !!r && (r.state === "asked" || r.state === "running" || r.state === "stopping");
const second = () => new Promise((done) => setTimeout(done, 1000));

/** `start` resolves once the new balance is on the page and throws when none came. `onBalance` reads the
 *  figures again. `outcome` is how the read followed here ended: one from another day is not news. */
export function useConsoleRead(onBalance: () => Promise<unknown>) {
  const [read, setRead] = useState<ConsoleRead | null>(null);
  const [outcome, setOutcome] = useState<{ state: "done" | "stopped" | "failed"; error?: string } | null>(null);
  const run = useRef<Promise<void> | null>(null);

  const follow = useCallback((first: Promise<ConsoleRead>) => {
    run.current ??= (async () => {
      setOutcome(null);
      try {
        let r = await first;
        for (let silent = 0; going(r);) {
          setRead(r);
          await second();
          try { r = await api.consoleRead(); silent = 0; }
          catch (e) { if (++silent === 10) throw e; }        // a hub that restarts is back within seconds
        }
        if (r.state === "done") await onBalance();
        setRead(r);
        setOutcome({ state: r.state === "done" || r.state === "stopped" ? r.state : "failed", error: r.error ?? undefined });
        if (r.state !== "done") throw new Error(r.error ?? r.state);
      } catch (e) {
        setRead((r) => r && { ...r, state: "idle" });
        setOutcome((o) => o ?? { state: "failed", error: "The hub did not answer. Try again." });
        throw e;
      }
    })().finally(() => { run.current = null; });
    return run.current;
  }, [onBalance]);

  const start = useCallback(() => run.current ?? follow(api.startConsoleRead()), [follow]);
  const stop = useCallback(() => {
    setRead((r) => r && { ...r, state: "stopping" });
    api.stopConsoleRead().catch(() => {});
  }, []);
  // a read started on another device, or before this page was opened, is followed too
  useEffect(() => {
    api.consoleRead().then((r) => {
      if (going(r)) follow(Promise.resolve(r)).catch(() => {});
      else setRead((was) => was ?? r);
    }).catch(() => {});
  }, [follow]);

  return { read, outcome, start, stop };
}

/** The read's button, its progress with Stop, how it ended, and the way to type the balance instead. */
export default function ReadBalance({ read, outcome, start, stop, left, children }:
  Omit<ReturnType<typeof useConsoleRead>, "read"> & {
    read: ConsoleRead;
    /** the balance as the page shows it, once there is one */
    left: string | null;
    /** the form to type it */
    children: ReactNode;
  }) {
  const [typing, setTyping] = useState(false);
  const busy = going(read);
  const s = read.seconds ?? 0;
  const part = Math.min(95, Math.round((s / Math.max(read.usual, 1)) * 100));
  const said = busy ? `Reading the billing page in ${read.browser}` : outcome?.state === "done" ? `Read${left ? `: ${left} left` : ""}.`
    : outcome?.state === "stopped" ? "Stopped. The figures are the ones from before." : outcome?.error ?? "";
  return (
    <>
      <section className="section bare console-read" data-testid="console-read" data-state={busy ? read.state : outcome?.state ?? "idle"}>
        {busy ? (
          <div className="read-going">
            <div className="read-words">
              <b>{read.state === "stopping" ? "Stopping…" : `Reading the billing page in ${read.browser}`}</b>
              <span>{s} s · {s > read.usual * 2 ? "longer than usual, it stops by itself" : `usually about ${read.usual} s`}</span>
            </div>
            <button className="linkout" disabled={read.state === "stopping"} onClick={stop}><b>Stop</b></button>
            <div className="read-bar" role="progressbar" aria-label="Reading the balance" aria-valuemin={0} aria-valuemax={100} aria-valuenow={part}>
              <i style={{ width: `${part}%` }} />
            </div>
          </div>
        ) : (
          <div className="read-idle">
            <button className="linkout" onClick={() => { start().catch(() => {}); }}>
              <div><b>Read the balance now</b><span>on the Console, in {read.browser} · about {read.usual} s</span></div>
            </button>
            <button className="read-type" aria-expanded={typing} onClick={() => setTyping(!typing)}>Type it instead</button>
          </div>
        )}
        <p className={`read-said${outcome?.state === "failed" && !busy ? " err" : ""}`} role="status"
           data-quiet={busy || !said ? "" : undefined}>{said}</p>
      </section>
      {typing && !busy && children}
    </>
  );
}
