import 'package:flutter/material.dart';

import 'blue_hour.dart';

/// Format only selector kinds understood by the controller. Identity and Work
/// navigation still use the campaign ID, never this display name.
class CampaignTitle extends StatelessWidget {
  factory CampaignTitle(String selector) {
    final separator = selector.indexOf(':');
    final tag = separator < 0
        ? null
        : switch (selector.substring(0, separator)) {
            'milestone' => 'Milestone',
            'label' => 'Label',
            _ => null,
          };
    if (tag != null) {
      final name = selector.substring(separator + 1).trim();
      if (name.isNotEmpty) return CampaignTitle._(name, tag);
    }
    return CampaignTitle._(selector, null);
  }

  const CampaignTitle._(this.name, this.tag);

  final String name;
  final String? tag;
  String get spoken => tag == null ? name : '$name, $tag';

  @override
  Widget build(BuildContext context) {
    final type = Theme.of(context).textTheme;
    final roles = BlueHourRoles.of(context);
    return Semantics(
      container: true,
      header: true,
      label: spoken,
      excludeSemantics: true,
      child: Wrap(
        spacing: 8,
        runSpacing: 4,
        crossAxisAlignment: WrapCrossAlignment.center,
        children: [
          Text(
            name,
            style: tag == null
                ? type.titleMedium?.copyWith(fontFamily: 'monospace')
                : type.titleMedium,
          ),
          if (tag case final kind?)
            DecoratedBox(
              decoration: BoxDecoration(
                color: roles.accent,
                borderRadius: BorderRadius.circular(4),
              ),
              child: Padding(
                padding: const EdgeInsets.symmetric(horizontal: 6, vertical: 2),
                child: Text(
                  kind,
                  style: type.labelMedium?.copyWith(color: roles.onAccent),
                ),
              ),
            ),
        ],
      ),
    );
  }
}
