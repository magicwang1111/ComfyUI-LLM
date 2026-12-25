"""Loopback-only Agent panel regression in Chrome with a simulated API."""
import os
from pathlib import Path
from playwright.sync_api import sync_playwright


def main():
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv('CHROME_PATH'))
        page = browser.new_page()
        page.route('**/*', lambda r: r.fulfill(body='<html></html>', content_type='text/html'))
        page.goto('http://127.0.0.1/')
        source = (Path(__file__).resolve().parents[1] / 'web/agent_task.js').read_text(encoding='utf8')
        page.evaluate('''() => {
            window.app = {registerExtension: ext => window.ext = ext};
            window.calls = [];
            window.api = {apiURL: url=>url, async fetchApi(url) {
                calls.push(url);
                const reply = data => ({ok:true,json:async()=>data});
                if(url.endsWith('/recover')) return new Promise(resolve => window.resume=()=>resolve(reply({})));
                if(url.includes('summary=1')) return reply(url.includes('before=one') ?
                    {items:[{id:'two',state:'completed',created:1}]} : {items:[{id:'one',state:'running',created:2}],next:'one'});
                return reply({state:'recovery_required',recoverable:true,children:[],events:[]});
            }};
        }''')
        page.add_script_tag(content='\n'.join(x for x in source.splitlines() if not x.startswith('import ')))
        data = page.evaluate('''async () => {
            class Agent {size=[300,200];addDOMWidget(k,t,p){this.panel=p;document.body.append(p);return {};}}
            await ext.beforeRegisterNodeDef(Agent,{name:'ComfyUI-LLM Agent Task'});
            const n=new Agent(); n.onNodeCreated();
            const [,cancel,recover,refresh,history]=n.panel.children;
            await refresh.onclick();history.value='more';await history.onchange();
            history.value='one';history.onchange();await new Promise(r=>setTimeout(r,20));
            const pending=recover.onclick();await recover.onclick();
            history.value='two';history.onchange();resume();await pending;
            const result=[Array.from(history.options,o=>o.value),n.properties.agent_task_id,
                          calls.filter(c=>c.endsWith('/recover')).length];
            n.onRemoved();return result;
        }''')
        assert data == [['', 'one', 'two'], 'two', 1], data
        print('History cursor, double click guard and stale response isolation passed')
        browser.close()


if __name__ == '__main__':
    main()
