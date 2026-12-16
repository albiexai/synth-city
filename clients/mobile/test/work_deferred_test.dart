import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/blue_hour.dart';
import 'package:synth_mobile/factory_client.dart';
import 'package:synth_mobile/read_components.dart';
import 'package:synth_mobile/work_screens.dart';

import 'factory_fixture.dart';
import 'work_scope_fixture.dart';

final class _Wire implements FactoryTransport {
  _Wire(this.page);
  final Map<String, dynamic> page;

  @override
  Future<FactoryResponse> request(
    Uri uri, {
    String? session,
    Map<String, Object?>? post,
  }) async => uri.path.endsWith('/campaigns') ? liveCampaigns() : ok(page);

  @override
  void close() {}
}

// The real deferred example, with the category of its one row replaced.
// A page read with another filter reports that filter, as the controller does.
Map<String, dynamic> deferredWith(
  String category, [
  String filter = 'deferred',
]) {
  final page = fixture('work-items', 'deferred');
  final row = (page['items'] as List).first as Map<String, dynamic>;
  row['category'] = category;
  (page['filters'] as Map<String, dynamic>)['category'] = filter;
  return page;
}

void main() {
  final origin = Uri.https('controller.invalid');

  test('a deferred row decodes and keeps its category', () async {
    final client = FactoryClient(
      transport: _Wire(fixture('work-items', 'deferred')),
    );
    addTearDown(client.close);
    final page = await client.workItems(origin, category: 'deferred');
    expect(page.items.map((row) => row.category), ['deferred']);
    expect(page.items.single.state, 'deferred');
    expect(workCategoryLabels['deferred'], 'Deferred');
  });

  test(
    'a category from a newer controller does not fail the page and keeps its value',
    () async {
      final client = FactoryClient(
        transport: _Wire(deferredWith('later', 'all')),
      );
      addTearDown(client.close);
      final page = await client.workItems(origin, category: 'all');
      expect(page.items.single.category, 'later');
    },
  );

  for (final (category, filter) in [
    ('deferred', 'deferred'),
    ('later', 'all'),
  ]) {
    testWidgets('Work shows a $category row without breaking the list', (
      t,
    ) async {
      await t.binding.setSurfaceSize(const Size(390, 844));
      addTearDown(() => t.binding.setSurfaceSize(null));
      final client = FactoryClient(
        transport: _Wire(deferredWith(category, filter)),
        now: t.binding.clock.now,
      );
      addTearDown(client.close);
      await t.pumpWidget(
        MaterialApp(
          theme: blueHourTheme(Brightness.light),
          home: WorkListScreen(
            client: client,
            origin: origin,
            category: filter,
            onSignInRequired: () => fail('Unexpected 401'),
          ),
        ),
      );
      await t.pumpAndSettle();
      expect(find.widgetWithText(StatusChip, 'Deferred'), findsOneWidget);
      expect(find.widgetWithText(StatusChip, 'Unknown state'), findsNothing);
      // Only a category the app does not know is named as unknown, beside the state.
      expect(
        find.text('Category: Unknown'),
        category == 'later' ? findsOneWidget : findsNothing,
      );
    });
  }
}
