import json
import sqlite3
import unittest
from collections import Counter
from types import SimpleNamespace
from unittest.mock import patch

from analysis.location_fallback import geocode, run_fallback


class Geo:
    def __init__(self):
        self.db = sqlite3.connect(':memory:')
        self.stats = Counter()
    def lookup(self, name, cc):
        places = {'France': {'name': 'France', 'country': 'France', 'country_code': 'FR',
                            'admin_region': None, 'latitude': 46., 'longitude': 2.,
                            'precision': 'country', 'geocoding_source': 'test'}}
        return ([places[name]] if name in places else []), {}


def event():
    return {'event_id': 'a', 'title': 'Flood in France', 'summary': '', 'articles': [],
            'entities': [], 'map_locations': [], 'primary_location': None, 'location_status': 'UNRESOLVED'}


def row():
    return {'event_id': '0', 'location_name': 'France', 'city': '', 'region': '',
            'country': 'France', 'country_code': 'FR', 'location_type': 'country',
            'confidence': .9, 'evidence': 'Flood in France', 'reason': 'Reported venue'}


# 이 테스트의 모의 클라이언트는 웹 검색이 없는 기존 Grok 경로 전용이다.
@patch.dict('os.environ', LOCATION_PIPELINE='legacy')
class FallbackTests(unittest.TestCase):
    def test_retry_and_cache_and_country_precision(self):
        geo = Geo()
        response = SimpleNamespace(status='completed', output_text=json.dumps({'results': [row()]}),
                                   usage=SimpleNamespace(input_tokens=10, output_tokens=5))
        client = SimpleNamespace(responses=SimpleNamespace(create=unittest.mock.Mock(side_effect=[ValueError('temporary'), response])))
        with patch('analysis.location_api.get_client', return_value=client), patch.dict('os.environ', {'LOCATION_LLM_LIMIT': '10'}):
            e = event(); run_fallback([e], [{'initial_candidates': []}], geo)
            self.assertEqual(e['location_status'], 'RESOLVED')
            self.assertTrue(e['primary_location']['coordinate_is_approximate'])
            self.assertEqual(geo.stats['llm_retries'], 1)
            e2 = event(); run_fallback([e2], [{'initial_candidates': []}], geo)
            self.assertEqual(e2['location_status'], 'RESOLVED')
            self.assertEqual(client.responses.create.call_count, 2)
    def test_invalid_response_not_cached(self):
        geo = Geo()
        response = SimpleNamespace(status='completed', output_text='{}', usage=None)
        client = SimpleNamespace(responses=SimpleNamespace(create=unittest.mock.Mock(return_value=response)))
        with patch('analysis.location_api.get_client', return_value=client), patch.dict('os.environ', {'LOCATION_LLM_RETRIES': '0'}):
            e = event(); run_fallback([e], [{'initial_candidates': []}], geo)
        self.assertEqual(e['location_status'], 'UNRESOLVED')
        self.assertEqual(geo.db.execute('SELECT count(*) FROM location_inference').fetchone()[0], 0)
    def test_global_and_low_confidence_do_not_geocode(self):
        geo = Geo(); r = row(); r['location_type'] = 'global'
        self.assertIsNone(geocode(r, geo))
        r['location_type'] = 'country'; r['confidence'] = .2
        self.assertIsNone(geocode(r, geo))
