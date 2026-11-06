"""Direct application selection for a workspace without process query services."""


class DirectApplicationTargets:
    def invalidate(self):
        pass

    def probe(self, context, force=False):
        _, pattern, target = context
        if pattern:
            return {'ok': False, 'error': '当前工作台未绑定进程探测能力', 'candidates': []}
        return {'ok': True, 'direct': True, 'target': target, 'candidates': [],
                'layer': {'name': None, 'appbrand_index': None}}

    def select(self, context, token):
        result = self.probe(context)
        if not result['ok']:
            return None, result['error']
        if not context[2]:
            return None, '请先选择要采集的应用'
        return {'pid': None, 'name': context[2]}, None
