import 'package:flutter/material.dart';

import 'read_scaffold.dart' show localStamp;

/// The Overview's first observation-age bucket is less than one minute old.
/// A controller timestamp ahead of the device cannot establish freshness.
bool isRecentObservation(Duration age) => !age.isNegative && age.inMinutes == 0;

/// Time until the next visible label change, including recovery from clock skew.
Duration nextAgeChange(Duration age) {
  if (age.isNegative) return -age;
  if (age.inHours == 0) return Duration(minutes: age.inMinutes + 1) - age;
  if (age.inDays == 0) return Duration(hours: age.inHours + 1) - age;
  return Duration(days: age.inDays + 1) - age;
}

String _relativeAge(Duration age) {
  if (age.inMinutes == 0) return 'just now';
  if (age.inHours == 0) return '${age.inMinutes} min ago';
  if (age.inDays == 0) return '${age.inHours} h ago';
  return '${age.inDays} d ago';
}

/// Short visible time, with the full device-local timestamp available without
/// sight (TalkBack) or a screen reader (long press).
class RelativeTimeLabel extends StatelessWidget {
  const RelativeTimeLabel.read({
    super.key,
    required this.time,
    required this.now,
  }) : _observation = false;

  const RelativeTimeLabel.observed({
    super.key,
    required this.time,
    required this.now,
  }) : _observation = true;

  final DateTime time;
  final DateTime now;
  final bool _observation;

  @override
  Widget build(BuildContext context) {
    final age = now.difference(time);
    final verb = _observation ? 'Observed' : 'Read';
    final description = _observation
        ? 'Observation time'
        : 'Last successful read';
    final relative = age.isNegative
        ? (_observation ? 'Controller time is ahead' : 'Read time is ahead')
        : '$verb ${_relativeAge(age)}';
    final absolute = '$description: ${localStamp(time)} (local)';
    final theme = Theme.of(context);
    return Semantics(
      container: true,
      label: '$relative. $absolute',
      excludeSemantics: true,
      child: Tooltip(
        message: absolute,
        excludeFromSemantics: true,
        child: ConstrainedBox(
          constraints: const BoxConstraints(minWidth: 48, minHeight: 48),
          child: Align(
            widthFactor: 1,
            heightFactor: 1,
            alignment: AlignmentDirectional.centerStart,
            child: Text(
              relative,
              style: theme.textTheme.bodyMedium!.copyWith(
                color: theme.colorScheme.onSurfaceVariant,
              ),
            ),
          ),
        ),
      ),
    );
  }
}
