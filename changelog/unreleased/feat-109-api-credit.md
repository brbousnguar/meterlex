### Added
- The Quota tab's switch gains **API credit** beside Week and 5 hours: the monthly Claude API credit a Claude plan brings to the Console org, spent since it renewed against an even month, where this rate lands by the renewal (or the day it runs out), what is left a day, each Console workspace this calendar month against its spend limit, the credit's month against its pace, and the spend by UTC day. The Console's costs land hours late, so the figures, the pace and the rate end where the Console says they are complete. Closes #109.
- Collector 0.13.0 reads the Console's cost API by day and workspace with an Admin API key every 15 minutes: `credits --anthropic-ask` saves a pasted key in a private file, and `--anthropic-credit`, `--anthropic-renews` and `--anthropic-cap WORKSPACE=USD` set what the API doesn't report.

### Fixed
- On the credits month line, today's readout compares the figure with the even pace where the figure ends, as the pace chip does, not at the end of the day.
