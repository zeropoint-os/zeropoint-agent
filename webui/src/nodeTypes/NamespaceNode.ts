import { NamespaceCreator } from '../creators/NamespaceCreator';
import { creator } from './registry';

@creator(NamespaceCreator)
export class NamespaceNode {
    static get type() {
        return 'namespace';
    }
}
