### Added
- **API credit** works without an Admin key (#115): type the balance the Console's billing page shows, and the page gives the credit against an even month, what a day may cost to last to the renewal, and the day it runs out. Between two balances, and after the last one, the hub follows the credit with what the agents' replies cost, raised by as much as the balances show they miss. A balance typed again within the hour replaces the one before, and the last one can be taken back.
- **By agent**, on the same page: what each OpenClaw agent's replies cost since the credit renewed, its share and its last seven days, with a line for everything else, and the agents by day.
- A reply keeps the provider that billed it when the harness says so (`provider` in `/api/ingest`), so an agent on a Claude plan doesn't count against the credit.

### Fixed
- Collector 0.14.0 reads OpenClaw's Brotli-compressed events (through Node, which OpenClaw brings; `METERLEX_NODE` names another). It skipped them without a word, so OpenClaw replies had stopped counting. An event it can't read now holds its place and is read again on the next run. After updating, run the collector once with `run --full`: it sends the skipped replies that OpenClaw still keeps, and gives the earlier ones their provider. Until then the credit's estimate is too high and **By agent** too low.
