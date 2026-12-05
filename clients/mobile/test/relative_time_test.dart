import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/relative_time.dart';

void main() {
  testWidgets(
    'a cached list ages without a new read and catches up on resume',
    (t) async {
      final clock = t.binding.clock.now;
      final read = clock();
      final app = MaterialApp(
        home: Scaffold(
          body: RelativeReadTime(time: read, clock: clock),
        ),
      );
      await t.pumpWidget(app);
      expect(find.text('Read just now'), findsOneWidget);
      await t.pump(const Duration(minutes: 2));
      expect(find.text('Read 2 min ago'), findsOneWidget);
      t.binding.handleAppLifecycleStateChanged(AppLifecycleState.paused);
      await t.pump(const Duration(hours: 1));
      t.binding.handleAppLifecycleStateChanged(AppLifecycleState.resumed);
      await t.pump();
      expect(find.text('Read 1 h ago'), findsOneWidget);
      expect(
        find.bySemanticsLabel(
          RegExp(r'Read 1 h ago\. Last successful read: .+ \(local\)'),
        ),
        findsOneWidget,
      );
    },
  );
}
