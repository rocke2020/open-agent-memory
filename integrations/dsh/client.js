window.__ModuleLoader__.load({
  id: '@rocke-dong/oam-dsh',
  factory(require) {
    const React = require('react');
    const h = React.createElement;
    const dictionaries = {
      en: {
        title:'Personal memory', url:'DeepSeek URL', key:'DeepSeek API key', advanced:'Advanced settings',
        model:'DeepSeek model ID', embedding:'External embedding URL', embeddingModel:'External embedding model ID', embeddingKey:'External embedding API key',
        connect:'Connect', connecting:'Connecting to personal memory…', help:'Use a private DSH profile on a computer running Docker with Compose.',
        connected:'Memory connected', example:'Try saying “My bicycle is named Juniper.” Once your memory is ready, open a new chat and ask what you named your bicycle.',
        offline:'OAM is offline. Start Docker, then reconnect with your settings.', saving:'Saving memory…', ready:'Ready to recall', 'save-failed':'Memory could not be saved. Check the OAM worker and model connection.',
        'status-unavailable':'Unable to check memory status.', 'existing-server':'This profile uses an existing OAM server.',
        INVALID_CONFIGURATION:'Check the model URL and required fields.', DEEPSEEK_AUTH_FAILED:'DeepSeek rejected the API key. Check the key and select Connect again.',
        DEEPSEEK_PROBE_FAILED:'DeepSeek could not complete a request. Check the URL and model ID.',
        EMBEDDING_PROBE_FAILED:'Check the external embedding URL, model ID and key.',
        EMBEDDING_SPACE_CHANGED:'This profile already has memories indexed with a different embedding configuration.',
        PERSONAL_PROVIDER_UNREACHABLE:'OAM cannot reach the model service from Docker. Enter an address reachable from the container.',
        DOCKER_UNAVAILABLE:'Start Docker with Compose, then select Connect again.',
        PERSONAL_STATE_INVALID:'The saved personal memory configuration could not be read.',
        PERSONAL_RUNTIME_FAILED:'OAM could not start. Check that Docker can run the personal OAM image and try again.',
      },
      zh: {
        title:'个人记忆', url:'DeepSeek 地址', key:'DeepSeek API 密钥', advanced:'高级设置',
        model:'DeepSeek 模型 ID', embedding:'外部嵌入服务地址', embeddingModel:'外部嵌入模型 ID', embeddingKey:'外部嵌入服务密钥',
        connect:'连接', connecting:'正在连接个人记忆…', help:'请在运行 Docker 和 Compose 的电脑上使用仅限本人访问的 DSH 配置。',
        connected:'记忆已连接', example:'试着说“我的自行车叫杜松”。记忆保存就绪后，在新对话中问自行车叫什么。',
        offline:'OAM 未运行。请启动 Docker，然后重新连接。', saving:'正在保存记忆…', ready:'记忆已就绪', 'save-failed':'未能保存记忆。请检查 OAM 工作进程和模型连接。',
        'status-unavailable':'暂时无法查看记忆状态。', 'existing-server':'此配置已连接现有的 OAM 服务。',
        INVALID_CONFIGURATION:'请检查模型地址和必填项。', DEEPSEEK_AUTH_FAILED:'DeepSeek 拒绝了此密钥。请检查密钥并重新连接。',
        DEEPSEEK_PROBE_FAILED:'DeepSeek 未能完成请求。请检查服务地址和模型 ID。',
        EMBEDDING_PROBE_FAILED:'请检查外部嵌入服务地址、模型 ID 和密钥。',
        EMBEDDING_SPACE_CHANGED:'此配置中已有使用其他嵌入配置索引的记忆。',
        PERSONAL_PROVIDER_UNREACHABLE:'Docker 中的 OAM 无法连接模型服务。请填写容器可访问的地址。',
        DOCKER_UNAVAILABLE:'请启动 Docker 和 Compose，然后重新连接。',
        PERSONAL_STATE_INVALID:'无法读取已保存的个人记忆配置。',
        PERSONAL_RUNTIME_FAILED:'OAM 未能启动。请检查 Docker 是否能运行 OAM 个人版镜像，然后重试。',
      },
    };

    async function request(name, form, signal) {
      const send = globalThis.__DSH_TRANSPORT__?.fetch ?? globalThis.fetch;
      const response = await send(new URL('api/oam-personal/' + name, document.baseURI).href, form
        ? {method:'POST', headers:{'content-type':'application/json'}, body:JSON.stringify(form), credentials:'same-origin', signal}
        : {credentials:'same-origin', signal});
      const result = await response.json();
      if (!response.ok) throw new Error(Object.hasOwn(dictionaries.en, result.error) ? result.error : 'PERSONAL_RUNTIME_FAILED');
      return result.state;
    }

    function Settings({t}) {
      const [state, setState] = React.useState('loading');
      const [error, setError] = React.useState('');
      const [busy, setBusy] = React.useState(false);
      React.useEffect(() => {
        if (busy) return;
        const abort = new AbortController();
        let timer;
        const refresh = async () => {
          try {
            const next = await request('status', undefined, abort.signal);
            if (!abort.signal.aborted) {
              setState(next);
              setError(previous => previous === 'status-unavailable' ? '' : previous);
            }
          } catch {
            if (!abort.signal.aborted) setError('status-unavailable');
          } finally { if (!abort.signal.aborted) timer = setTimeout(refresh, 3000); }
        };
        refresh();
        return () => { abort.abort(); clearTimeout(timer); };
      }, [busy]);
      async function connect(event) {
        event.preventDefault();
        const form = event.currentTarget;
        const values = Object.fromEntries(new FormData(form));
        setBusy(true); setError('');
        try {
          setState(await request('connect', values));
          form.reset();
        } catch (failure) { setError(Object.hasOwn(dictionaries.en, failure.message) ? failure.message : 'PERSONAL_RUNTIME_FAILED'); }
        finally { setBusy(false); }
      }
      const field = (name, label, type, required = false, placeholder = '') => h('label', {style:{display:'grid', gap:4, marginBlock:'0.7em'}},
        t(label), h('input', {name,type,required,placeholder,autoComplete:type === 'password' ? 'new-password' : 'off',spellCheck:false}));
      const showForm = state === 'unconfigured' || state === 'offline' || busy;
      return h('section', {style:{maxWidth:480, padding:'0.75rem'}},
        h('h2', null, t('title')),
        state === 'offline' && h('p', {role:'status'}, t('offline')),
        showForm && h('form', {onSubmit:connect}, h('p', null, t('help')),
          field('deepseekApiKey','key','password',true),
          h('details', null, h('summary', null, t('advanced')),
            field('deepseekUrl','url','url',false,'https://api.deepseek.com'),field('modelId','model','text',false,'deepseek-flash'),
            field('embeddingUrl','embedding','url'),field('embeddingModel','embeddingModel','text'),field('embeddingKey','embeddingKey','password')),
          h('button', {type:'submit', disabled:busy, style:{marginTop:'1em'}}, t(busy ? 'connecting' : 'connect'))),
        !showForm && state !== 'loading' && h('p', {role:'status'}, t(state)),
        ['connected','saving','ready'].includes(state) && h('p',null,t('example')),
        error && h('p',{role:'alert'},t(error)));
    }

    return {
      inject:['slots','locale'],
      apply(ctx) {
        ctx.effect(() => ctx.locale.register('oam-personal', dictionaries));
        const t = ctx.locale.bind('oam-personal');
        ctx.slots.inject('settings.section', () => ctx.slots.register({
          name:'settings.section', id:'oam-personal', label:() => t('title'), inject:() => ({t}),
        }, Settings));
      },
    };
  },
});
