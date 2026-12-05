part of 'factory_client.dart';

enum CampaignFilter { live, finished }

enum CampaignStatus { active, finishing, finished, unknown }

int _count(Object? value) {
  final count = _expect<int>(value);
  if (count < 0) throw const FactoryReadException();
  return count;
}

final class CampaignMeasure {
  const CampaignMeasure._({
    this.value,
    this.reason,
    this.coverage,
    this.unknownCount,
    this.reasons = const [],
  });

  final int? value;
  final String? reason;
  final String? coverage;
  final int? unknownCount;
  final List<String> reasons;

  static CampaignMeasure _decode(Object? value) {
    if (value == null) return const CampaignMeasure._();
    final data = _expect<_Json>(value);
    final count = data['value'];
    final unknown = data['unknown_count'];
    final reasons = _expect<List<Object?>?>(data['reasons']);
    return CampaignMeasure._(
      value: count == null ? null : _count(count),
      reason: _expect<String?>(data['reason']),
      coverage: _expect<String?>(data['coverage']),
      unknownCount: unknown == null ? null : _count(unknown),
      reasons: reasons == null || reasons.isEmpty
          ? const []
          : List.unmodifiable(reasons.map(_expect<String>)),
    );
  }
}

final class CampaignSource {
  const CampaignSource._(this.kind, this.asOf);

  final String kind;
  final DateTime asOf;

  static CampaignSource? _decode(Object? value) {
    if (value == null) return null;
    final data = _expect<_Json>(value);
    final kind = _expect<String>(data['kind']);
    if (kind != 'live' && kind != 'frozen') throw const FactoryReadException();
    return CampaignSource._(
      kind,
      _parseInstant(data['as_of'], allowNaiveUtc: true),
    );
  }
}

final class Campaign {
  const Campaign._({
    required this.id,
    required this.teamId,
    required this.teamName,
    required this.selector,
    required this.status,
    required this.startedAt,
    required this.finishedAt,
    required this.merged,
    required this.inScope,
    required this.source,
  });

  final int id;
  final int? teamId;
  final String? teamName;
  final String selector;
  final CampaignStatus status;
  final DateTime startedAt;
  final DateTime? finishedAt;
  final CampaignMeasure merged;
  final CampaignMeasure inScope;
  final CampaignSource? source;

  static Campaign _decode(Object? value) {
    final row = _expect<_Json>(value);
    final finished = row['finished_at'];
    final teamId = _expect<_Json?>(row['team'])?['id'];
    return Campaign._(
      id: _positiveId(row['id']),
      teamId: teamId == null ? null : _positiveId(teamId),
      teamName: _optionalLabel(row['team'], 'name'),
      selector: _expect<String>(row['selector']),
      status: switch (_expect<String>(row['status'])) {
        'active' => CampaignStatus.active,
        'finishing' => CampaignStatus.finishing,
        'finished' => CampaignStatus.finished,
        _ => CampaignStatus.unknown,
      },
      startedAt: _parseInstant(row['started_at'], allowNaiveUtc: true),
      finishedAt: finished == null
          ? null
          : _parseInstant(finished, allowNaiveUtc: true),
      merged: CampaignMeasure._decode(row['merged']),
      inScope: CampaignMeasure._decode(row['in_scope']),
      source: CampaignSource._decode(row['source']),
    );
  }
}

final class CampaignPage {
  const CampaignPage._(this.items, this.nextCursor, this.total, this.finished);

  final List<Campaign> items;
  final String? nextCursor;
  // The screen lists both statuses; the wire's total is only for this filter.
  final int total;
  final int finished;

  static CampaignPage _decode(_Json data, CampaignFilter filter) {
    final rows = _expect<List<Object?>>(data['campaigns']);
    final total = _count(data['total']);
    final counts = _expect<_Json>(data['counts']);
    final live = _count(counts['live']);
    final finished = _count(counts['finished']);
    final hasMore = _expect<bool>(data['has_more']);
    final cursor = _expect<String?>(data['next_cursor']);
    if (total < rows.length ||
        hasMore != (cursor != null) ||
        (hasMore && (cursor!.isEmpty || rows.isEmpty))) {
      throw const FactoryReadException();
    }
    return CampaignPage._(
      List.unmodifiable(rows.map(Campaign._decode)),
      cursor,
      total + (filter == CampaignFilter.live ? finished : live),
      finished,
    );
  }
}
