### Fixed
- `credits --anthropic-ask` takes an API key scoped to the organization as well as an Admin key, so an individual Console account can track its Claude API credit without becoming a team organization. It tries the key on the cost API first and writes it only when Anthropic answers it (#111)
