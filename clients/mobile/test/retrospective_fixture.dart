Map<String, Object?> finalHealth(String stamp, {bool recorded = true}) => {
  'schema_version': 1,
  'campaign_id': 9,
  'source': recorded ? 'frozen' : 'unavailable',
  'as_of': recorded ? stamp : null,
  'item_time': recorded ? {'items': 6, 'timed': 4} : null,
  'item_time_reason': recorded ? null : 'no_snapshot',
  'cost': {
    'coverage': recorded ? 'partial' : 'unavailable',
    'value_usd': recorded ? 4.82 : null,
  },
};

Map<String, Object?> storedPace(String stamp, {bool recorded = true}) => {
  'status': recorded ? 'answered' : 'not_requested',
  'pace_summary': recorded
      ? {
          'snapshot_version_id': 31,
          'snapshot_version': 1,
          'stale': true,
          'author_role': 'leader',
          'author_label': 'Release coordinator',
          'created_at': stamp,
          'findings': [
            {
              'title': 'Most of the wait came before dispatch',
              'reading':
                  'The median queue wait was 9 minutes for the five measured items.',
              'figures': [
                {
                  'path': 'flow.queued.median_seconds',
                  'label': 'Median queue wait',
                  'value': '9.0',
                  'unit': 'minutes',
                  'coverage': 'partial',
                  'sample_count': 5,
                },
              ],
            },
          ],
        }
      : null,
};
