from pathlib import Path

def replace_file(name, replacements):
    p = Path(__file__).parent / name
    text = p.read_text(encoding='utf-8')
    for old, new in replacements:
        assert old in text, (name, old[:100])
        text = text.replace(old, new, 1)
    p.write_text(text, encoding='utf-8')

replace_file('notion_task_client.py', [
    ('PROP_ACTUAL_SOURCE = "Actual Source"', 'PROP_ACTUAL_SOURCE = "Actual Source"\nPROP_AGENT_REQUEST = "Agent Request"'),
    ('def validate_schema(self) -> List[str]:', 'def validate_schema(self, strict: bool = False) -> List[str]:'),
    ('            return issues\n\n        required_props', '            if strict:\n                raise NotionTaskError(issues[0])\n            return issues\n\n        required_props'),
    ('        if issues:\n            logger.warning(', '''        if strict:
            request_prop = schema.get(PROP_AGENT_REQUEST, {})
            if request_prop.get("type") != "rich_text":
                issues.append("Agent Request (Text) is required for registration recovery")
            options = self._select_or_status_options(schema.get(PROP_TIME_BLOCK))
            expected = {"0:00-7:00", "7:00-12:00", "12:00-18:00", "18:00-24:00"}
            if options is None or not expected <= options:
                issues.append("Time Block options are missing")
            for name, expected_type in EXPECTED_PROPERTY_TYPES.items():
                if schema.get(name, {}).get("type") != expected_type:
                    issues.append(f"{name}: expected type {expected_type}")
            if issues:
                raise NotionTaskError("Notion schema validation failed: " + "; ".join(issues))
        if issues:
            logger.warning('''),
])

# Insert optional request id without changing the legacy call signature order.
p = Path(__file__).parent / 'notion_task_client.py'
s = p.read_text(encoding='utf-8')
start = s.index('    def create_task(')
end = s.index('    @_synchronized', start)
part = s[start:end]
sig_end = part.index('    ) -> str:')
part = part[:sig_end] + '        request_id: Optional[str] = None,\n' + part[sig_end:]
anchor = '        properties = self._filter_known_properties(properties)'
part = part.replace(anchor, '''        if request_id:
            existing = self._query_all({"property": PROP_AGENT_REQUEST,
                                        "rich_text": {"equals": request_id}})
            if existing:
                return existing[0]["id"]
            properties[PROP_AGENT_REQUEST] = _rich_text(request_id)
''' + anchor)
s = s[:start] + part + s[end:]
# Strict writes prevent partial success after schema changes at runtime.
start = s.index('    def _filter_known_properties(')
end = s.index('    @staticmethod', start)
s = s[:start] + '''    def _filter_known_properties(self, properties: Dict[str, Any]) -> Dict[str, Any]:
        schema = self._schema_properties()
        if not schema:
            raise NotionTaskError("Notion schema unavailable; refusing partial write")
        missing = set(properties) - set(schema)
        wrong = [name for name in properties if name in schema and
                 schema[name].get("type") is not None and
                 schema[name]["type"] != next(iter(properties[name]))]
        if missing or wrong:
            raise NotionTaskError(f"Notion schema mismatch: missing={sorted(missing)}, wrong_type={wrong}")
        return properties

''' + s[end:]
idx = s.index('    def get_tasks_due_today(')
s = s[:idx] + '''    @_synchronized
    def defer_task(self, page_id: str) -> None:
        properties = self._filter_known_properties({
            PROP_STATUS: {"status": {"name": STATUS_DEFERRED}},
            PROP_SCHEDULED_START: {"date": None},
            PROP_TIME_BLOCK: {"select": None},
        })
        try:
            self._call_with_retry(self.client.pages.update, page_id=page_id, properties=properties)
        except Exception as exc:
            raise NotionTaskError(str(exc), code=getattr(exc, "code", None) or _transport_error_code(exc)) from exc

    def get_today_tasks(self, user_id: str, today: Optional[date] = None) -> List[Dict[str, Any]]:
        today = today or self._today()
        return self._query_all({"and": [
            {"property": PROP_SLACK_USER, "rich_text": {"equals": user_id}},
            {"property": PROP_STATUS, "status": {"does_not_equal": STATUS_DONE}},
            {"or": [
                {"property": PROP_DUE_DATE, "date": {"on_or_before": today.isoformat()}},
                {"property": PROP_SCHEDULED_START, "date": {"equals": today.isoformat()}},
                {"property": PROP_STATUS, "status": {"equals": STATUS_IN_PROGRESS}},
            ]},
        ]})

''' + s[idx:]
p.write_text(s, encoding='utf-8')

# Avoid constructor network discovery in tests; transport is blocked globally as well.
for p in (Path(__file__).parent / 'tests').glob('test_*.py'):
    s = p.read_text(encoding='utf-8')
    s = s.replace('api_key="dummy", database_id="dummy-db")',
                  'api_key="dummy", database_id="dummy-db", data_source_id="ds-dummy")')
    p.write_text(s, encoding='utf-8')
