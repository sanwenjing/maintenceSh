FROM repo.local.com/alpine:v3.23

RUN sed -i "s|https://dl-cdn.alpinelinux.org|http://repo.local.com:8080|g" /etc/apk/repositories \
 && apk add --no-cache pjproject pjproject-dev swig python3 python3-dev build-base wget openssl-dev \
 && rm -rf /var/cache/apk/*

RUN wget -q -O /tmp/pj.tar.gz https://ghproxy.net/https://github.com/pjsip/pjproject/archive/refs/tags/2.16.tar.gz \
 && mkdir -p /src && tar xzf /tmp/pj.tar.gz -C /src --strip-components=1 \
 && cp /usr/include/pj/config_site.h /src/pjlib/include/pj/config_site.h \
 && echo "site config: " && grep -c . /src/pjlib/include/pj/config_site.h

WORKDIR /src/pjsip-apps/src/swig
RUN swig -c++ -python \
      -I/usr/include \
      -I../../../pjlib/include \
      -I../../../pjlib-util/include \
      -I../../../pjnath/include \
      -I../../../pjmedia/include \
      -I../../../pjsip/include \
      -I../../../pjsua2/include \
      -o pjsua2_wrap.cpp pjsua2.i \
 && echo "swig ok" && ls -l pjsua2_wrap.cpp

RUN g++ -shared -fPIC pjsua2_wrap.cpp -o _pjsua2.so \
      -I/usr/include/python3.12 -I/usr/include \
      -I../../../pjlib/include -I../../../pjlib-util/include \
      -I../../../pjnath/include -I../../../pjmedia/include -I../../../pjsip/include -I../../../pjsua2/include \
      -lpjsua2 -lpjsua -lpjsip-ua -lpjsip-simple -lpjsip -lpjmedia-codec -lpjmedia \
      -lpjnath -lpjlib-util -lssl -lcrypto \
 && echo "g++ ok" && ls -l _pjsua2.so

RUN python3 -c "import sys; sys.path.insert(0,'/src/pjsip-apps/src/swig'); import pjsua2; print('import ok', pjsua2.__file__)"
