// One observer per dashboard. A deferred job always reads the latest zoom,
// labels and pin. Disconnecting also invalidates already queued callbacks.
(function () {
  'use strict';
  window.PerfChartViewport=function(options) {
    if(typeof IntersectionObserver!=='function')return null;
    var jobs=new Map(), closed=false;
    var observer=new IntersectionObserver(function(entries) {
      if(closed)return;
      var drawn=false;
      for(var entry of entries) {
        var card=jobs.get(entry.target);
        if(!card)continue;
        card.inView=entry.isIntersecting;
        if(!card.inView || !card.pendingDraw)continue;
        if(options.once){
          observer.unobserve(entry.target);
          jobs.delete(entry.target);
        }
        var draw=card.pendingDraw;
        card.pendingDraw=null;
        draw();
        if(options.afterDraw)options.afterDraw(card);
        drawn=true;
      }
      if(drawn && options.afterBatch)options.afterBatch();
    }, {root:options.root||null, rootMargin:options.margin});
    return {
      observe:function(element,card) {
        if(closed)return;
        jobs.set(element,card);
        observer.observe(element);
      },
      disconnect:function(){
        closed=true;
        observer.disconnect();
        jobs.clear();
      }
    };
  };
})();
