"""Offline regression against the installed plugin in an isolated HERMES_HOME."""
import hermes_bootstrap
import json, unittest, os
from types import SimpleNamespace
from pathlib import Path
from gateway.session_worker_construct import route_runtime
from hermes_cli import runtime_provider as rp
from providers import get_provider_profile
slug = 'mistral-vibe-acp'
url = 'acp://' + slug
model = slug + '/zai-glm-5-3'

def check_runtime(name, base=url, launch=None, entry=slug, surface='local'):
    cfg = {'model':{'provider':name,'default':model, 'base_url':launch or base},'providers':{entry:{'name':'Mistral Vibe ACP','base_url':base,'discover_models':False,'models':[model]}}}
    if surface == 'local':
        policy = SimpleNamespace(request_json=json.dumps({'base_url':launch} if launch else {}))
        runtime, fallback = route_runtime(policy, cfg, model, None)
        assert fallback is None
        return runtime
    with rp.frozen_runtime_config(cfg):
        return rp.resolve_runtime_provider(requested=name,target_model=model,explicit_base_url=launch)

class Parity(unittest.TestCase):
    def test_selection(self):
        # Run this file from the INSTALLED Hermes tree (see README Verify):
        #   cd <hermes tree> && PYTHONPATH=$PWD venv/bin/python3 <repo>/tests/test_acp_route_parity.py
        # The resolver under test must carry the named-route patch marker; an
        # unpatched tree must fail here, not silently pass.
        from hermes_cli import runtime_provider_custom as _rpc
        self.assertIn('ACP_NAMED_PROCESS_ROUTE', Path(_rpc.__file__).read_text())
        self.assertEqual(get_provider_profile(slug).auth_type,'external_process')
        for surface in ('local','resolver'):
            for provider in (slug,'custom:'+slug):
                for launch in (None,url):
                    with self.subTest(surface=surface, provider=provider,launch=launch):
                        r=check_runtime(provider,launch=launch,surface=surface)
                        self.assertEqual(r.get('requested_provider'),provider)
                        self.assertEqual(r['base_url'],url)
                        self.assertEqual(get_provider_profile(r['provider']).auth_type,'external_process',r['provider'])
                        self.assertTrue(r['command'])
                        self.assertTrue(any(x.endswith('vibe_acp_rotator.py') for x in r['args']))
    def test_http_and_unrelated(self):
        for name,base,launch,entry in [('custom:'+slug,'https://example.invalid/v1',None,slug),('custom:'+slug,url,'https://example.invalid/v1',slug),('custom:unrelated',url,None,'unrelated'),('custom:'+slug,'acp://other',None,slug),('custom:unrelated','https://example.invalid/v1',None,'unrelated')]:
            with self.subTest(name=name,base=base,launch=launch):
                r=check_runtime(name,base,launch,entry)
                self.assertEqual(r['provider'],'custom')
                self.assertFalse(r.get('command'))
                self.assertEqual(r['base_url'],launch or base)
if __name__=='__main__': unittest.main()
