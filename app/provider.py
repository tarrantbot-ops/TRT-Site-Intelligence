"""Lazy existing-connection adapter; recording stays usable if AI is unavailable."""
import os
from .site_intelligence.errors import SiteIntelligenceError

class ExistingConnectionProvider:
    def status(self):
        from .clients import llm
        token, _ = llm.token()
        return {'reasoning_configured': bool(token), 'transcription_configured': bool(os.environ.get('OPENAI_API_KEY'))}

    def process(self, job_input):
        from .site_intelligence.openai_provider import TRTOpenAIProvider
        try:
            adapter=TRTOpenAIProvider(os.environ)
        except RuntimeError:
            raise SiteIntelligenceError('ai_connection_unavailable','The saved AI connection needs to be reconnected. Your recording and photographs are safely saved; retry after reconnecting.',503,retryable=False)
        return adapter.process(job_input)

provider=ExistingConnectionProvider()
