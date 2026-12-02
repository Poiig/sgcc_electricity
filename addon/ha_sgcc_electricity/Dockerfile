# 默认 Docker Hub；实际构建以 build.yaml 的 build_from 为准（可改加速源后重建）
ARG BUILD_FROM=docker.io/poiigzhao/sgcc_electricity:latest
FROM ${BUILD_FROM}

COPY run.sh /run.sh
RUN chmod a+x /run.sh

CMD ["/run.sh"]
