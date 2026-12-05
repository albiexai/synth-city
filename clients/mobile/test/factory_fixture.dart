import 'dart:convert';
import 'dart:io';

import 'package:synth_mobile/factory_client.dart';

Map<String, dynamic> fixture(String file, String scenario) =>
    jsonDecode(
          File(
            '../../backend/tests/factory/fixtures/v1-p04/$file.json',
          ).readAsStringSync(),
        )[scenario]['response']
        as Map<String, dynamic>;

FactoryResponse ok(Map<String, dynamic> value) =>
    FactoryResponse(200, utf8.encode(jsonEncode(value)));
