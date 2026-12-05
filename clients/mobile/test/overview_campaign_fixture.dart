import 'package:synth_mobile/factory_client.dart';

import 'factory_fixture.dart';

const campaignListPath = '/api/v1/factory/campaigns';

FactoryResponse liveCampaignPage(
  List<Map<String, Object?>> rows, {
  String? next,
  int? total,
}) => ok({
  'schema_version': 1,
  'generated_at': '2026-12-05T12:00:00Z',
  'campaigns': rows,
  'total': total ?? rows.length,
  'counts': {'live': total ?? rows.length, 'finished': 0},
  'has_more': next != null,
  'next_cursor': next,
});

Map<String, Object?> liveCampaignRow(
  int id,
  int? teamId, {
  String status = 'active',
}) => {
  'id': id,
  'team': {'id': teamId, 'name': 'Crew $teamId'},
  'selector': 'milestone:$id',
  'status': status,
  'started_at': '2026-12-05T08:00:00Z',
  // Deliberately different: headlines must come from the team summary.
  'merged': {'value': 98},
  'in_scope': {'value': 99},
};

Map<String, Object?> teamCampaign({
  String status = 'active',
  int done = 12,
  int? scope = 18,
  int? closed = 6,
}) => {
  'campaign_status': status,
  'done_count': done,
  'in_scope_count': scope,
  'closed_without_delivery_count': closed,
};
