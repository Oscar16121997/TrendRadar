# coding=utf-8
import os, json, csv, html, sys, time
from pathlib import Path
from datetime import datetime, timedelta, timezone
from collections import deque
import requests

BASE='https://api.tikhub.io'
PROFILE=BASE+'/api/v1/douyin/web/handler_user_profile_v2'
SHORT=BASE+'/api/v1/douyin/web/fetch_user_profile_by_short_id'
UID=BASE+'/api/v1/douyin/web/fetch_user_profile_by_uid'
POSTS=BASE+'/api/v1/douyin/app/v3/fetch_user_post_videos'
DS='https://api.deepseek.com/chat/completions'
MODEL='deepseek-flash'
CONFIG=Path('config/marketing_accounts.json')
OUT=Path(os.getenv('MARKETING_OUTPUT_DIR','output/marketing_trend'))
WEIGHTS={'category_fit_score':.20,'youth_participation_score':.30,'overseas_suitability_score':.30,'story_clarity_score':.10,'visual_potential_score':.10}
MAX_PAGES=3

def as_int(x):
    try: return int(x) if x not in (None,'') else None
    except (TypeError,ValueError): return None

def walk(root):
    q,seen=deque([root]),set()
    while q:
        x=q.popleft()
        if isinstance(x,dict):
            if id(x) in seen: continue
            seen.add(id(x)); yield x
            q.extend(v for v in x.values() if isinstance(v,(dict,list)))
        elif isinstance(x,list): q.extend(v for v in x if isinstance(v,(dict,list)))

def get(s,key,url,params):
    r=s.get(url,params=params,headers={'Authorization':'Bearer '+key},timeout=60)
    try: d=r.json()
    except ValueError: raise RuntimeError('TikHub non-JSON HTTP '+str(r.status_code))
    if r.status_code!=200: raise RuntimeError('TikHub HTTP '+str(r.status_code)+': '+str(d)[:350])
    if isinstance(d,dict) and d.get('code') not in (None,0,200,'0','200'): raise RuntimeError('TikHub API error: '+str(d)[:350])
    return d

def resolve(s,key,identifier):
    ident=str(identifier).strip()
    tests=[(PROFILE,{'unique_id':ident},'抖音号')]
    if ident.isdigit(): tests=[(SHORT,{'short_id':ident},'短ID'),(UID,{'uid':ident},'UID')]+tests
    errors=[]
    for url,params,label in tests:
        try:
            d=get(s,key,url,params)
            for x in walk(d):
                sec=x.get('sec_uid') or x.get('sec_user_id')
                if sec:return {'sec_user_id':str(sec),'nickname':str(x.get('nickname') or ''),'resolved_by':label}
            errors.append(label+': sec_user_id missing')
        except Exception as e: errors.append(label+': '+str(e)[:100])
    raise RuntimeError('账号解析失败：'+'；'.join(errors))

def find_posts(d):
    for x in walk(d):
        for k in ('aweme_list','item_list','items','videos'):
            a=x.get(k)
            if isinstance(a,list) and (not a or isinstance(a[0],dict)):return a
    return []

def norm(raw,account,stamp):
    x=raw
    for _ in range(5):
        if isinstance(x.get('aweme_info'),dict):x=x['aweme_info'];break
        if isinstance(x.get('data'),dict):x=x['data']
        else:break
    st=x.get('statistics') or x.get('stats') or {}; au=x.get('author') or {}
    vid=str(x.get('aweme_id') or x.get('item_id') or '').strip(); ts=as_int(x.get('create_time'))
    dt=datetime.fromtimestamp(ts,timezone.utc) if ts else None
    share=x.get('share_info') or {}; url=('snssdk1128://aweme/detail/'+vid if vid else '')
    return {'video_id':vid,'title':str(x.get('desc') or x.get('title') or '').strip(),'author':str(au.get('nickname') or account['name']),
      'account_name':account['name'],'account_identifier':account['identifier'],'likes':as_int(st.get('digg_count') or st.get('like_count')),
      'collects':as_int(st.get('collect_count') or st.get('favorite_count')),'comments':as_int(st.get('comment_count')),
      'shares':as_int(st.get('share_count')),'publish_timestamp':ts,'publish_time_utc':dt.isoformat() if dt else '',
      'video_url':str(url or ''),'captured_at_utc':stamp}

def collect(s,key,account,profile,cutoff,stamp):
    out=[]; cur=0; pages=0; older=False; missing=0
    for _ in range(MAX_PAGES):
        d=get(s,key,POSTS,{'sec_user_id':profile['sec_user_id'],'max_cursor':cur,'count':20,'sort_type':0})
        pages+=1; arr=find_posts(d)
        if not arr:break
        for raw in arr:
            v=norm(raw,account,stamp)
            if not v['video_id'] or not v['publish_timestamp']:continue
            dt=datetime.fromtimestamp(v['publish_timestamp'],timezone.utc)
            if dt<cutoff:older=True;continue
            if v['collects'] is None:missing+=1;continue
            if v['likes'] is not None and v['likes']>2000 and v['collects']>100:out.append(v)
        nxt=None; more=False
        for x in walk(d):
            if x.get('max_cursor') is not None:nxt=x['max_cursor']
            if x.get('has_more') is not None:more=str(x['has_more']).lower() in ('1','true','yes')
        if older or not more or nxt is None or str(nxt)==str(cur):break
        cur=nxt;time.sleep(.25)
    return out,{'pages_checked':pages,'qualified_videos':len(out),'missing_collect_count':missing,'reached_older_than_7_days':older}

def parse_json(txt):
    txt=(txt or '').strip()
    if txt.startswith(chr(96)*3):txt=txt.split('\n',1)[-1].removesuffix(chr(96)*3).strip()
    a,b=txt.find('{'),txt.rfind('}')
    if a<0 or b<a:raise ValueError('DeepSeek JSON parse failed')
    return json.loads(txt[a:b+1])

def score(videos,cats):
    key=os.getenv('DEEPSEEK_API_KEY','').strip()
    if not key:raise RuntimeError('Missing DEEPSEEK_API_KEY')
    s=requests.Session(); calls=scored=failed=0
    sysmsg=('你是面向英语受众的短视频选题编辑。只能依据标题/文案和互动数字判断，没有观看画面或评论，不得编造。'
      +'类目只能从：'+'、'.join(cats)+'。分类时优先识别具体主题，可多标签但必须选一个主要分类。新增青年生活方式（年轻人的日常生活、生活习惯、工作/娱乐方式）、青年消费文化（消费偏好、购物习惯、品牌趋势、消费观念）、青年社交文化（社交方式、网络语言、交友习惯、群体互动）、青年参与与创造（年轻人发起、创造、参与或推动的网络/社会/文化活动）。年轻人参与并不要求娱乐属性；生活方式或消费行为即使没有明显热点娱乐元素，也应归入相应青年类目。五项0-100整数：category_fit_score类目匹配20%、youth_participation_score中国年轻人参与度30%、'
      +'overseas_suitability_score海外适配度30%、story_clarity_score故事清晰10%、visual_potential_score视觉潜力10%。程序计算加权总分。海外适配度必须由DeepSeek评分，面向英语受众及海外短视频传播场景。'
      +'中国年轻人参与度：90-100=年轻人是核心创造者或主要参与者；75-89=广泛参与并推动事件；60-74=明显相关但非主体；40-59=参与较弱；0-39=基本无关。'+'海外适配度：90-100=海外普通观众无需大量背景知识即可理解，具有强烈普适情绪/视觉冲击/反差/新奇性和明确故事钩子；75-89=对英语受众有明显吸引力，少量背景解释即可讲清；60-74=有一定吸引力但偏中国本土或需要解释；40-59=文化/语言/背景门槛较高，海外受众兴趣有限；0-39=高度依赖本土语境、难以解释或缺少海外观看动机。评估对象是英语受众（尤其美国、英国、加拿大、澳大利亚等），不要把中国平台热度直接等同于海外适配度；也不要因为内容发生在中国就自动扣分。'
      +'年轻人主动创造的消费习惯、生活方式、社交行为、网络文化、潮流及社会现象均可高分，不要求娱乐属性；区分创造者/参与者与旁观者。'
      +'subject_summary中文一句最多35字，具体说明人物/事件是什么；content_angle中文最多30字；'
      +'选题地域过滤规则：只保留核心主题属于中国国内的内容。topic_region必须严格填写以下之一：中国国内、国外、不明确。核心事件/人物/潮流发生在中国国内，或主题本身是中国社会、人物、娱乐、网红、网络文化，选中国国内；核心主题发生在中国以外的任何国家或地区（包括韩国、日本、美国、欧洲及其他地区），包括当地新闻、政治社会事件、外国明星/网红/娱乐、海外网络潮流，选国外；标题信息不足以判断地域，选不明确。若只是顺带提到外国、作比较，或主体仍是中国国内内容，不要判为国外。不要因为单个国家关键词误删。最终只保留topic_region=中国国内；国外和不明确都不进入报告。'
      +'english_hook简短自然英文开场；confidence为high/medium/low。资料不足须说明，不可猜。只输出JSON：'
      +'{"items":[{"id":0,"categories":[],"primary_category":"","category_fit_score":0,"youth_participation_score":0,"overseas_suitability_score":0,"story_clarity_score":0,"visual_potential_score":0,"subject_summary":"","content_angle":"","english_hook":"","topic_region":"不明确","confidence":"low"}]}')
    for start in range(0,len(videos),12):
        batch=videos[start:start+12]; rows=[{'id':i,'account':v['account_name'],'title':v['title'],'likes':v['likes'],'collects':v['collects'],'comments':v['comments']} for i,v in enumerate(batch)]
        try:
            r=s.post(DS,headers={'Authorization':'Bearer '+key,'Content-Type':'application/json'},json={'model':MODEL,'messages':[{'role':'system','content':sysmsg},{'role':'user','content':json.dumps(rows,ensure_ascii=False)}],'thinking':{'type':'disabled'},'temperature':.2,'max_tokens':8192,'response_format':{'type':'json_object'}},timeout=120)
            calls+=1;r.raise_for_status(); ans=parse_json(r.json()['choices'][0]['message']['content']); byid={int(x['id']):x for x in ans.get('items',[]) if 'id' in x}
            for i,v in enumerate(batch):
                a=byid.get(i)
                if not a:v['ai_status']='missing';continue
                for k in WEIGHTS:v[k]=max(0,min(100,as_int(a.get(k)) or 0))
                v['overall_score']=round(sum(v[k]*w for k,w in WEIGHTS.items()))
                
                v['categories']=[x for x in a.get('categories',[]) if x in cats]; primary=a.get('primary_category')
                v['primary_category']=primary if primary in cats else (v['categories'][0] if v['categories'] else '未分类')
                for k in ('subject_summary','content_angle','english_hook'):v[k]=str(a.get(k) or '')[:200]
                region=str(a.get('topic_region') or '不明确').strip()
                v['topic_region']=region if region in ('中国国内','国外','不明确') else '不明确'
                conf=str(a.get('confidence') or 'low').lower();v['confidence']=conf if conf in ('high','medium','low') else 'low';v['ai_status']='completed';scored+=1
        except Exception as e:
            failed+=1;print('DeepSeek批次失败：'+str(e),file=sys.stderr)
            for v in batch:v['ai_status']='failed'
    return {'calls':calls,'scored':scored,'failed_batches':failed,'model':MODEL}

def write_reports(videos,summary):
    OUT.mkdir(parents=True,exist_ok=True); videos.sort(key=lambda v:(v.get('overall_score',-1),v.get('likes',-1)),reverse=True)
    jp,cp,hp=OUT/'marketing_trend.json',OUT/'marketing_trend.csv',OUT/'marketing_trend.html'
    jp.write_text(json.dumps({'summary':summary,'videos':videos,'weights':WEIGHTS},ensure_ascii=False,indent=2),encoding='utf-8')
    cols=['rank','overall_score','primary_category','account_name','author','title','likes','collects','publish_time_utc','video_url','category_fit_score','youth_participation_score','overseas_suitability_score','story_clarity_score','visual_potential_score','subject_summary','content_angle','english_hook','confidence']
    with cp.open('w',newline='',encoding='utf-8-sig') as f:
        w=csv.DictWriter(f,fieldnames=cols,extrasaction='ignore');w.writeheader()
        for rank,v in enumerate(videos,1):row=dict(v);row['rank']=rank;w.writerow(row)
    cards=[]
    for rank,v in enumerate(videos,1):
        url=html.escape(v.get('video_url') or '',quote=True); vid=html.escape(str(v.get('video_id') or ''),quote=True); web='https://www.douyin.com/video/'+vid if vid else ''; link=('<a href="'+url+'">手机打开抖音 App ↗</a>'+(' · <a href="'+web+'">网页备用</a>' if web else '')) if url else ''
        cards.append('<article><div class="topline"><b>#'+str(rank)+' · '+str(v.get('overall_score','—'))+'分</b><span class="category">'+html.escape(v.get('primary_category','未分类'))+'</span></div><h2>'+html.escape(v.get('title') or '（无标题）')+'</h2><div class="meta">'+html.escape(v.get('account_name',''))+' · '+format(v.get('likes') or 0,',')+'赞 · '+format(v.get('collects') or 0,',')+'收藏</div><p class="summary">'+html.escape(v.get('subject_summary') or '标题信息不足，需人工核实。')+'</p><div class="links">'+link+'</div><details><summary>评分细项 / 英文开场</summary><p>类目 '+str(v.get('category_fit_score','—'))+' · 年轻人参与 '+str(v.get('youth_participation_score','—'))+' · 故事 '+str(v.get('story_clarity_score','—'))+' · 海外适配 '+str(v.get('overseas_suitability_score','—'))+' · 视觉 '+str(v.get('visual_potential_score','—'))+'</p><p>'+html.escape(v.get('content_angle') or '')+'</p><p>'+html.escape(v.get('english_hook') or '')+'</p></details></article>')
    doc='<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1"><title>营销号趋势</title><style>body{font-family:-apple-system,BlinkMacSystemFont,Arial,sans-serif;background:#f5f7fb;color:#192432;max-width:760px;margin:0 auto;padding:7px}h1{font-size:19px;line-height:1.2;margin:3px 0 5px}.intro{font-size:11px;line-height:1.35;color:#64748b;margin:2px 0}article{background:#fff;border:1px solid #e1e5eb;border-radius:9px;padding:8px 9px;margin:6px 0}.topline{display:flex;justify-content:space-between;align-items:center;font-size:12px;line-height:1.2}.category{font-size:10px;color:#64748b;background:#f1f5f9;padding:2px 5px;border-radius:5px}h2{font-size:14px;line-height:1.25;margin:4px 0 3px;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}.meta{font-size:10px;color:#64748b;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;line-height:1.35}.summary{font-size:12px;line-height:1.35;margin:4px 0;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}.links{font-size:11px;line-height:1.3;margin-top:4px}.links a{color:#2457d6;text-decoration:none;font-weight:600}details{font-size:10px;color:#64748b;margin-top:4px}details summary{cursor:pointer}details p{font-size:10px;line-height:1.35;margin:3px 0}footer{font-size:10px;color:#94a3b8;padding:7px 2px}@media(max-width:480px){body{padding:5px}article{padding:7px 8px;margin:5px 0}h2{font-size:13px}.summary{font-size:11px}}</style><h1>营销号趋势</h1><div class="intro">近7天 · 点赞&gt;2000 · 收藏&gt;100 · 按AI综合分排序</div><div class="intro">监控 '+str(summary['account_count'])+' 个账号 · 解析成功 '+str(summary['accounts_resolved'])+' · 入选 '+str(summary['qualified_videos'])+' · 排除国外主题 '+str(summary['excluded_overseas'])+' 条 · 地域不明确 '+str(summary['unclear_region'])+' 条 · 未完成分类 '+str(summary['not_classified'])+' 条</div>'+(''.join(cards) if cards else '<p>没有符合条件的视频。</p>')+'<footer>每个账号最多检查3页（每页20条）；AI仅分析标题和互动数据。</footer></html>'
    hp.write_text(doc,encoding='utf-8');return [jp,cp,hp]

def main():
    if not CONFIG.exists():raise FileNotFoundError(str(CONFIG))
    cfg=json.loads(CONFIG.read_text(encoding='utf-8'));key=os.getenv('TIKHUB_API_KEY','').strip()
    if not key:raise RuntimeError('Missing TIKHUB_API_KEY')
    stamp=datetime.now(timezone.utc).isoformat();cutoff=datetime.now(timezone.utc)-timedelta(days=7);s=requests.Session()
    found={}; statuses=[];profile_calls=pages=0
    for a in cfg['accounts']:
        row={'name':a['name'],'identifier':a['identifier'],'status':'failed'}
        try:
            profile_calls+=1;p=resolve(s,key,a['identifier']);posts,meta=collect(s,key,a,p,cutoff,stamp);row.update(meta);row['status']='ok';row['resolved_nickname']=p['nickname'];row['resolved_by']=p['resolved_by']
            for v in posts:found.setdefault(v['video_id'],v)
            pages+=meta['pages_checked'];print(a['name']+'：达标 '+str(len(posts))+' 条')
        except Exception as e:row['error']=str(e)[:500];print('账号失败 '+a['name']+'：'+str(e),file=sys.stderr)
        statuses.append(row);time.sleep(.25)
    videos=list(found.values());qualified_before_filter=len(videos);ai=score(videos,cfg['categories']) if videos else {'calls':0,'scored':0,'failed_batches':0,'model':MODEL}
    excluded_overseas=sum(1 for v in videos if v.get('ai_status')=='completed' and v.get('topic_region')=='国外')
    unclear_region=sum(1 for v in videos if v.get('ai_status')=='completed' and v.get('topic_region')=='不明确')
    unclassified=sum(1 for v in videos if v.get('ai_status')!='completed')
    videos=[v for v in videos if v.get('ai_status')=='completed' and v.get('topic_region')=='中国国内']
    summary={'detector':'营销号趋势','captured_at_utc':stamp,'account_count':len(cfg['accounts']),'accounts_resolved':sum(x['status']=='ok' for x in statuses),'qualified_videos':len(videos),'qualified_before_region_filter':qualified_before_filter,'excluded_overseas':excluded_overseas,'unclear_region':unclear_region,'not_classified':unclassified,'scored_videos':ai['scored'],'accounts_attempted':profile_calls,'post_page_requests':pages,'ai_analysis':ai,'accounts':statuses,'filters':{'lookback_days':7,'likes_gt':2000,'collects_gt':100,'topic_region':'中国国内','exclude_overseas_topics':True,'exclude_unclear_region':True,'include_only_ai_classified_videos':True},'score_weights':WEIGHTS}
    for p in write_reports(videos,summary):print('REPORT: '+str(p))
    print(json.dumps(summary,ensure_ascii=False,indent=2))
    if summary['accounts_resolved']==0:raise RuntimeError('所有账号解析失败')

if __name__=='__main__':
    try:main()
    except Exception as e:print('营销号趋势失败：'+str(e),file=sys.stderr);raise SystemExit(1)
