# Copyright 2027 Bodapati Bharat Chandra. All rights reserved.
# Licensed under the Apache License, Version 2.0
# SPDX-License-Identifier: Apache-2.0
# Project: FactCheckAI — https://github.com/BharatChandra-sys/fake-news-extension
def explain(text):
    return list(set([w for w in text.lower().split() if len(w) > 4]))[:6]
