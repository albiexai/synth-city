import 'dart:async';

import 'package:flutter/material.dart';

import 'visible_refresh.dart' show VisibleRefresh;

String compactLocalTime(BuildContext context, DateTime instant) {
  final local = MaterialLocalizations.of(context);
  final time = instant.toLocal();
  final clock = local.formatTimeOfDay(
    TimeOfDay.fromDateTime(time),
    alwaysUse24HourFormat: MediaQuery.alwaysUse24HourFormatOf(context),
  );
  // Material's medium date spells out the month but omits the year.
  return '${local.formatMediumDate(time)}, ${local.formatYear(time)}, $clock';
}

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

/// Redraw at the next visible age boundary, without triggering a factory read.
/// A long Retry-After can outlive several labels; a hidden tab needs no timer.
class ReadAgeClock extends StatefulWidget {
  const ReadAgeClock({
    super.key,
    required this.time,
    required this.clock,
    required this.builder,
    this.observedAt,
    this.futureCountdown = false,
  });

  final DateTime time;
  final DateTime? observedAt;
  final bool futureCountdown;
  final DateTime Function() clock;
  final Widget Function(BuildContext, DateTime) builder;

  @override
  State<ReadAgeClock> createState() => _ReadAgeClockState();
}

class _ReadAgeClockState extends State<ReadAgeClock>
    with WidgetsBindingObserver {
  Timer? _timer;

  @override
  void initState() {
    super.initState();
    WidgetsBinding.instance.addObserver(this);
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    _timer?.cancel();
    if (state == AppLifecycleState.resumed) setState(() {});
  }

  @override
  Widget build(BuildContext context) {
    final now = widget.clock();
    final current = VisibleRefresh.isCurrentOf(context);
    final lifecycle = WidgetsBinding.instance.lifecycleState;
    _timer?.cancel();
    if (current &&
        (lifecycle == null || lifecycle == AppLifecycleState.resumed)) {
      final age = now.difference(widget.time);
      var delay = widget.futureCountdown && age.isNegative
          ? _countdownDelay(-age)
          : nextAgeChange(age);
      if (widget.observedAt case final observed?) {
        final next = nextAgeChange(now.difference(observed));
        if (next < delay) delay = next;
      }
      _timer = Timer(delay, () => setState(() {}));
    }
    return widget.builder(context, now);
  }

  @override
  void dispose() {
    _timer?.cancel();
    WidgetsBinding.instance.removeObserver(this);
    super.dispose();
  }
}

class RelativeReadTime extends StatelessWidget {
  const RelativeReadTime({super.key, required this.time, required this.clock});

  final DateTime time;
  final DateTime Function() clock;

  @override
  Widget build(BuildContext context) => ReadAgeClock(
    time: time,
    clock: clock,
    builder: (_, now) => RelativeTimeLabel.read(time: time, now: now),
  );
}

Duration _countdownUnit(Duration left) {
  if (left > const Duration(days: 1)) return const Duration(days: 1);
  if (left > const Duration(hours: 1)) return const Duration(hours: 1);
  return const Duration(minutes: 1);
}

Duration _countdownDelay(Duration left) {
  final unit = _countdownUnit(left);
  final remainder = left.inMicroseconds % unit.inMicroseconds;
  return remainder == 0 ? unit : Duration(microseconds: remainder);
}

/// A reported event may be in the future; unlike an observation it carries no
/// implication about freshness or health.
class RelativeEventTime extends StatelessWidget {
  const RelativeEventTime({super.key, required this.time, required this.clock});

  final DateTime time;
  final DateTime Function() clock;

  static String _label(Duration age) {
    if (age.isNegative) {
      final left = -age;
      final unit = _countdownUnit(left);
      final count = (left.inMicroseconds / unit.inMicroseconds).ceil();
      final suffix = unit.inDays > 0 ? 'd' : unit.inHours > 0 ? 'h' : 'm';
      return 'in $count$suffix';
    }
    if (age.inMinutes == 0) return 'just now';
    if (age.inHours == 0) return '${age.inMinutes}m ago';
    if (age.inDays == 0) return '${age.inHours}h ago';
    return '${age.inDays}d ago';
  }

  @override
  Widget build(BuildContext context) {
    final offset = time.toLocal().timeZoneOffset;
    String pad(int n) => n.abs().toString().padLeft(2, '0');
    final absolute = '${compactLocalTime(context, time)} UTC${offset.isNegative ? '-' : '+'}'
        '${pad(offset.inHours)}:${pad(offset.inMinutes.abs() % 60)}';
    return ReadAgeClock(
      time: time,
      clock: clock,
      futureCountdown: true,
      builder: (context, now) {
        final relative = _label(now.difference(time));
        return Tooltip(
          message: absolute,
          excludeFromSemantics: true,
          child: ConstrainedBox(
            constraints: const BoxConstraints(minWidth: 48, minHeight: 48),
            child: Align(
              alignment: AlignmentDirectional.centerStart,
              child: Text(
                relative,
                semanticsLabel: '$relative. $absolute',
                style: Theme.of(context).textTheme.bodyMedium,
              ),
            ),
          ),
        );
      },
    );
  }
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
    final absolute = '$description: ${compactLocalTime(context, time)} (local)';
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
