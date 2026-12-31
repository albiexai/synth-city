part of 'factory_client.dart';

/// A value this old says nothing about the host now (host_reader.STALE_SECONDS).
const hostStaleAfter = Duration(seconds: 150);

const _critical = {
  'free_space': 'is almost full', 'free_files': 'has almost no file space left',
  'read_only': 'is read-only', 'growth': 'will be full soon',
};
const _warning = {
  'free_space': 'is low on space', 'free_files': 'is low on file space',
  'growth': 'fills unusually fast',
};
const _away = {
  'computer': 'The computer restarted.', 'sleep': 'The computer slept.',
  'controller': 'The controller did not run.',
};
// What the report can leave out of the values that this view reads.
const _needed = [
  'series', 'current_readings', 'current_folders', 'current_levels', 'current_holds', 'gap_teams',
];

typedef HostAway = ({DateTime from, DateTime to, String why});

final class HostStatus {
  const HostStatus._({
    this.supported = true,
    this.bounded = true,
    this.problems = const [],
    this.away,
    this.notStarted = const [],
    this.sampleAge = Duration.zero,
  });

  /// A controller older than 4.8 has no report.
  final bool supported;

  /// An unbounded report is large, so the app reads it only when the user asks.
  final bool bounded;

  /// Empty only when a complete and current report has no problem.
  final List<String> problems;
  final HostAway? away;

  /// Teams of the newest computer restart that still need a start.
  final List<String> notStarted;

  /// The age of the memory sample when the report arrived. It counts on.
  final Duration sampleAge;

  /// The report, and the teams whose names [notStarted] takes.
  static (HostStatus Function(List<String>), List<int>) _decode(_Json data, DateTime? serverTime) {
    final bounded = data['step_seconds'] != null;
    DateTime time(Object? value) => _parseInstant(value, allowNaiveUtc: true);
    List<_Json> rows(Object? value) =>
        _expect<List<Object?>>(value).map((row) => _expect<_Json>(row)).toList();
    final readings = rows(data['readings']);
    _Json? latest(_Json point) => point['latest'] as _Json?;

    // Names and folders: from the current readings. A disk without one keeps the name of its stored sample.
    final current = data['current_readings'] == null ? null : rows(data['current_readings']);
    final disks = <String, ({String name, String folders})>{};
    final unreadable = <String>[];
    void disk(Object? key, _Json row) {
      final folders = <(String, String)>[
        for (final folder in _expect<List<Object?>>(row['folders'] ?? const []))
          if (folder case [final String role, final Object? path])
            (role, path is String ? path : role.replaceAll('_', ' ')),
      ];
      final id = key as String? ?? 'folder:${folders.firstOrNull?.$2}';
      final name = id.startsWith('windows:') || folders.any((f) => f.$1 == 'windows_drive')
          ? 'Windows drive'
          : row['main'] == true
              ? 'Main disk'
              : folders.isNotEmpty && folders.every((f) => f.$1 == 'system')
                  ? 'Temporary files'
                  : folders.firstOrNull?.$2 ?? id;
      disks[id] = (name: name, folders: folders.map((f) => f.$2).join(', '));
    }

    for (final row in current ?? const <_Json>[]) {
      disk(row['source_key'], row);
      if (row['values'] == null) unreadable.add(disks.keys.last);
    }
    for (final point in readings.where((p) => p['kind'] == 'disk' && !disks.containsKey(p['source_key']))) {
      final values = latest(point)?['values'] as _Json?;
      if (values != null) disk(point['source_key'], values);
    }
    String name(String key) {
      final found = disks[key];
      if (found == null) return 'A disk';
      final shared = disks.values.where((d) => d.name == found.name).length > 1;
      return shared ? '${found.name} (${found.folders})' : found.name;
    }

    final holds = _expect<_Json>(data['current_holds']);
    final held = {
      for (final pair in _expect<List<Object?>>(holds['held']))
        if (pair case [final String source, final String reason]) (source, reason),
    };
    final levels = {
      for (final row in rows(data['current_levels']))
        (_expect<String>(row['source_key']), _expect<String>(row['reason'])):
            _expect<String>(row['level']),
    };
    String problem((String, String) key, String level) {
      final text = switch (key.$2) {
        'memory' => 'Memory is low',
        'swap' => 'Swap use is high',
        final reason => '${name(key.$1)} '
            '${(level == 'critical' ? _critical : _warning)[reason] ?? 'has a problem'}',
      };
      return held.contains(key) ? '$text (holds new work)' : text;
    }

    final memory = readings.where((p) => p['kind'] == 'memory').toList();
    // A bounded report marks the latest sample: a history point can have a later time.
    final sample = memory.map(latest).nonNulls.firstOrNull ?? (bounded ? null : memory.lastOrNull);
    final age = sample == null ? null : serverTime?.difference(time(sample['observed_at']));
    final memoryRead = sample != null && sample['values'] != null &&
        (age == null || age < hostStaleAfter);
    final leftOut = bounded ? _expect<_Json>(data['left_out']) : const <String, Object?>{};
    final problems = [
      if (_expect<bool>(holds['restoring']))
        'The factory reads the host after a start. New work waits.',
      if (current == null || serverTime == null || !bounded)
        'The state of the host is not known',
      for (final key in unreadable) '${name(key)} cannot be read',
      for (final MapEntry(:key, :value) in levels.entries) problem(key, value),
      // The memory hold starts before its level.
      for (final key in held)
        if (!levels.containsKey(key)) problem(key, 'critical'),
      if (!memoryRead) 'Memory cannot be read',
      if (_needed.any((key) => (leftOut[key] as int? ?? 0) > 0))
        'The report left some disks, folders, levels or teams out.',
    ];

    final gaps = rows(data['gaps']); // newest first
    final gap = gaps.firstOrNull;
    final restart = gaps.where((g) => g['kind'] == 'computer').firstOrNull;
    final waiting = [
      for (final row in rows(data['gap_teams']))
        if (restart != null && row['gap_id'] == restart['id'] && row['needs_start'] == true)
          _positiveId(row['preset_id']),
    ];
    return (
      (notStarted) => HostStatus._(
        notStarted: notStarted,
        bounded: bounded,
        problems: problems,
        sampleAge: memoryRead && age != null && !age.isNegative ? age : Duration.zero,
        away: gap == null
            ? null
            : (
                from: time(gap['started_at']),
                to: time(gap['ended_at']),
                why: _away[gap['kind']] ?? '',
              ),
      ),
      waiting,
    );
  }
}
