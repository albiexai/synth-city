import 'package:synth_mobile/factory_client.dart';

import 'factory_fixture.dart';

Map<String, dynamic> liveCampaign(int id, {int? team = 2, String status = 'active'}) => {
  'id': id,
  'team': team == null ? null : {'id': team, 'name': 'Team $team'},
  'status': status,
  'selector': 'milestone:release',
  'started_at': '2026-03-08T02:30:00',
  'merged': {'value': 2},
  'in_scope': {'value': 7},
  'source': {'kind': 'live', 'as_of': '2026-03-10T09:00:00'},
};

FactoryResponse liveCampaigns({List<Map<String, dynamic>> rows = const [], String? next}) => ok({
  'schema_version': 1,
  'generated_at': '2026-03-10T09:00:00',
  'campaigns': rows,
  'total': rows.length + (next == null ? 0 : 1),
  'counts': {'live': rows.length + (next == null ? 0 : 1), 'finished': 3},
  'has_more': next != null,
  'next_cursor': next,
});
