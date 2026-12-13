import { app } from "../../scripts/app.js";

app.registerExtension({
    name: "AppendFolderText.RunAllButton",
    async beforeRegisterNodeDef(nodeType, nodeData, app) {
        if (nodeData.name === "FolderImageIterator") {
            const onNodeCreated = nodeType.prototype.onNodeCreated;
            nodeType.prototype.onNodeCreated = function () {
                const r = onNodeCreated ? onNodeCreated.apply(this, arguments) : undefined;

                const folderWidget = this.widgets?.find(w => w.name === "folder_path");
                const idxWidget = this.widgets?.find(w => w.name === "index");

                // втосброс index в 0 при изменении пути к папке
                if (folderWidget && idxWidget) {
                    const origCallback = folderWidget.callback;
                    folderWidget.callback = function (value) {
                        idxWidget.value = 0;
                        if (origCallback) {
                            return origCallback.apply(this, arguments);
                        }
                    };
                }

                this.addWidget("button", "▶ апустить всю папку (до 2000 фото)", null, () => {
                    app.queuePrompt(0, 2000);
                });

                this.addWidget("button", "↺ Сбросить index в 0 и запустить", null, () => {
                    if (idxWidget) {
                        idxWidget.value = 0;
                    }
                    app.queuePrompt(0, 2000);
                });

                return r;
            };
        }
    }
});
