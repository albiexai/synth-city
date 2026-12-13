part of 'factory_client.dart';

final class CampaignHealth {
  const CampaignHealth._({
    required this.source,
    required this.asOf,
    required this.timed,
    required this.items,
    required this.itemTimeReason,
    required this.valueUsd,
    required this.costCoverage,
  });

  final String source;
  final DateTime? asOf;
  final int? timed;
  final int? items;
  final String? itemTimeReason;
  final double? valueUsd;
  final String costCoverage;

  static CampaignHealth _decode(_Json data, int requestedId) {
    if (_expect<int>(data['schema_version']) != 1 ||
        _positiveId(data['campaign_id']) != requestedId) {
      throw const FactoryReadException();
    }
    final source = _expect<String>(data['source']);
    if (source != 'frozen' && source != 'unavailable') {
      throw const FactoryReadException();
    }
    if (!data.containsKey('as_of') || !data.containsKey('item_time')) {
      throw const FactoryReadException();
    }
    final cutoff = data['as_of'];
    final section = _expect<_Json?>(data['item_time']);
    final items = section == null ? null : _count(section['items']);
    final timed = section == null ? null : _count(section['timed']);
    if (timed != null && timed > items!) throw const FactoryReadException();
    final cost = _expect<_Json>(data['cost']);
    final coverage = _expect<String>(cost['coverage']);
    final amount = _expect<num?>(cost['value_usd']);
    if (!cost.containsKey('value_usd') ||
        (coverage != 'full' &&
            coverage != 'partial' &&
            coverage != 'unavailable') ||
        (amount != null &&
            (!amount.isFinite || amount < 0 || coverage == 'unavailable')) ||
        (source == 'unavailable' &&
            (cutoff != null || section != null || coverage != 'unavailable'))) {
      throw const FactoryReadException();
    }
    return CampaignHealth._(
      source: source,
      asOf: cutoff == null ? null : _parseInstant(cutoff, allowNaiveUtc: true),
      timed: timed,
      items: items,
      itemTimeReason: _expect<String?>(data['item_time_reason']),
      valueUsd: amount?.toDouble(),
      costCoverage: coverage,
    );
  }
}

String _storedText(Object? value) {
  final text = _expect<String>(value);
  if (text.trim().isEmpty) throw const FactoryReadException();
  return text;
}

final class PaceFigure {
  const PaceFigure._(
    this.label,
    this.value,
    this.unit,
    this.coverage,
    this.sampleCount,
  );

  final String label;
  final String value;
  final String unit;
  final String? coverage;
  final int? sampleCount;

  static PaceFigure _decode(Object? value) {
    final figure = _expect<_Json>(value);
    final path = _storedText(figure['path']);
    final label = _expect<String?>(figure['label']);
    final amount = figure['value'];
    final sample = figure['sample_count'];
    return PaceFigure._(
      label == null || label.trim().isEmpty ? path : label,
      amount is num && amount.isFinite
          ? amount.toString()
          : _storedText(amount),
      _expect<String>(figure['unit']),
      _expect<String?>(figure['coverage']),
      sample == null ? null : _count(sample),
    );
  }
}

final class PaceFinding {
  const PaceFinding._(this.title, this.reading, this.figures);

  final String title;
  final String reading;
  final List<PaceFigure> figures;

  static PaceFinding _decode(Object? value) {
    final finding = _expect<_Json>(value);
    final figures = _expect<List<Object?>>(finding['figures']);
    if (figures.isEmpty) throw const FactoryReadException();
    return PaceFinding._(
      _storedText(finding['title']),
      _storedText(finding['reading']),
      List.unmodifiable(figures.map(PaceFigure._decode)),
    );
  }
}

final class CampaignPace {
  const CampaignPace._({
    required this.authorRole,
    required this.authorLabel,
    required this.snapshotVersion,
    required this.snapshotVersionId,
    required this.createdAt,
    required this.stale,
    required this.findings,
  });

  final String authorRole;
  final String authorLabel;
  final int snapshotVersion;
  final int snapshotVersionId;
  final DateTime createdAt;
  final bool stale;
  final List<PaceFinding> findings;

  static CampaignPace? _decode(_Json data) {
    if (!data.containsKey('pace_summary')) throw const FactoryReadException();
    final summary = _expect<_Json?>(data['pace_summary']);
    if (summary == null) return null;
    // The outer status and author describe the current request, not the
    // answered request that supplied these stored findings.
    final findings = _expect<List<Object?>>(summary['findings']);
    if (findings.isEmpty) throw const FactoryReadException();
    return CampaignPace._(
      authorRole: _storedText(summary['author_role']),
      authorLabel: _storedText(summary['author_label']),
      snapshotVersion: _positiveId(summary['snapshot_version']),
      snapshotVersionId: _positiveId(summary['snapshot_version_id']),
      createdAt: _parseInstant(summary['created_at']),
      stale: _expect<bool>(summary['stale']),
      findings: List.unmodifiable(findings.map(PaceFinding._decode)),
    );
  }
}
